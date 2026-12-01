"""SessionState v2 event sources (design item 3). [daveey]

Every source becomes ``store.emit_session``/``store.emit_card``; the store recomputes each affected lineage in full.

* :func:`emit_session` -- in-process facade (never raises) called by ``hermes_state_outcome.refresh_outcome``, which
  every turn start/end, subagent reap, notice and mute already funnels through.
* :class:`BoardWatcher` -- every committed ``task_events`` row of every local board and every Board replica
  (``kanban/sync-shadow/*.db``), whichever process wrote it: native change hints,
  short-lived reads and a per-file event-id cursor. Replica rows also refresh the per-session remote-card listing (cards on
  other gateways linked to this host's chats), so a newly synced link reaches its chat without a prior index row.
* :class:`StateWatcher` -- state.db commits by other processes: new transcript rows (turns, subagent children,
  whose parent is emitted too) and stored-outcome changes.
* :class:`ProcessWatcher` -- the process registry's content-free lifecycle wake; a per-chat digest of its live and
  finished jobs decides which chats changed.
* :class:`UserStepsWatcher` -- user-steps ``actions.sqlite3`` request create/resolve, per-session digest.

Native callbacks only enqueue sources. Captures run on the store worker, with
explicit retry deadlines for unreadable sources and unfinished event pages.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

MAX_EVENTS_PER_POLL = 5000


def emit_session(session_id: Optional[str], trigger: str = "manual") -> None:
    """Tell the running store (if any) that ``session_id`` changed. Never raises."""
    try:
        from hermes_session_state_store import current

        store = current()
        if store is not None and session_id:
            store.emit_session(str(session_id), trigger)
    except Exception:  # health: allow BLE001 -- shadow-mode hook must never break its caller
        logger.debug("session state emit failed", exc_info=True)


# A stamp younger than this can equal the stamp of a later write: file timestamps
# advance in clock ticks, and a restarted WAL is overwritten at an unchanged size.
_RACY_NS = 50_000_000
# A writer inside its commit is asked again this soon. Only while one holds the write lock.
_IN_FLIGHT_S = 0.05


def _observed(path: Path) -> Any:
    """The polled key (no native hints): ``data_version`` moves exactly when a commit becomes readable."""
    from tui_gateway.kanban_replica_observer import fingerprint

    stamp = fingerprint(path)
    return None if stamp is None else (stamp.path, stamp.ident, stamp.generation, stamp.data_version)


def _commit_in_flight(path: Path) -> bool:
    from hermes_cli.sqlite_commit_probe import commit_in_flight

    return commit_in_flight(path)


def _fingerprint(path: Path) -> Any:
    # Metadata only, after a native hint. Ignore reader-generated shm/atime churn.
    # A stat cannot see a WAL commit become visible; _Watched._moved asks the lock table.
    stamps = []
    for suffix in ('', '-wal', '-journal', '.facts-commit'):
        try:
            st = Path(str(path) + suffix).stat()
            stamps.append((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        except FileNotFoundError:
            stamps.append(None)
    return tuple(stamps)


def _open_ro(path: Path) -> sqlite3.Connection:
    from hermes_cli.kanban_generation import open_ro

    return open_ro(path, timeout=0.5)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()


class _Watched:
    """Decide whether a database must be read again.

    Under a native lease (``set_invalidator``): file stats, trusted only once no
    writer is inside a commit, and no retained connection. Polled by the store's
    tick (no native adapter): the retained ``data_version`` observer.
    """

    def __init__(self) -> None:
        self._stamps: dict[str, Any] = {}
        self._racy: set[str] = set()
        self._invalidate = None

    def set_invalidator(self, callback) -> None:
        self._invalidate = callback

    def _retry(self, delay=1.0) -> None:
        if self._invalidate is not None:
            self._invalidate(delay=delay)

    def _moved(self, path: Path) -> bool:
        key = str(path)
        if self._invalidate is None:
            stamp = _observed(path)
            if stamp is None and not Path(path).exists():
                stamp = ()  # absent is a known state, not an unreadable one
            if stamp is not None and self._stamps.get(key) == stamp:
                return False
            self._stamps[key] = stamp
            return True
        stamp = _fingerprint(path)
        if self._stamps.get(key) == stamp and key not in self._racy:
            return False  # nothing was written since a stamp taken with no commit in flight
        # Stat first, then the lock table, then the caller's read: with the write lock
        # free here, every write the stamp covers was published before that read.
        if _commit_in_flight(path):
            # Its frames are in the stamp and not yet readable. Keep no stamp, so the
            # read is repeated after the writer leaves, whatever its sync takes.
            self._stamps.pop(key, None)
            self._retry(_IN_FLIGHT_S)
            return True
        self._stamps[key] = stamp
        newest = max((max(part[3], part[4]) for part in stamp if part is not None), default=0)
        if time.time_ns() - newest < _RACY_NS:
            # Equality cannot be trusted yet: read now, and once more when the
            # stamp has aged. One bounded recheck per write burst, never a cadence.
            self._racy.add(key)
            self._retry(_RACY_NS / 1e9)
        else:
            self._racy.discard(key)
        return True


class BoardWatcher(_Watched):
    """See the module doc. ``boards()`` -> ``{slug: path}``, ``replicas()`` -> ``[path]``."""

    def __init__(self, store: Any, *, boards: Optional[Callable[[], dict[str, Path]]] = None,
                 replicas: Optional[Callable[[], list[Path]]] = None,
                 remote_cards: Optional[Callable[[], list[dict]]] = None) -> None:
        super().__init__()
        from hermes_session_state_collect import board_paths

        self.store = store
        self._boards = boards or board_paths
        self._replicas = replicas or _replica_paths
        self._remote_cards = remote_cards or _remote_cards
        self._cursors: dict[str, int] = {}
        self._remote: Optional[dict[str, str]] = None
        self._identities: dict[str, Any] = {}
        self._known_paths: Optional[set[str]] = None
        self._listing_stale = False  # the last listing read failed

    @staticmethod
    def _listing_sources() -> list[Path]:
        from hermes_constants import get_hermes_home

        # The file the listing is projected from (kanban_session_activity._origin_ledger_fingerprint).
        return [Path(get_hermes_home()) / "kanban" / "origin-ledger.db"]

    def __call__(self) -> None:
        boards, replicas = self._boards(), self._replicas()
        paths = {str(p) for p in [*boards.values(), *replicas]}
        listing = self._remote is None or self._listing_stale
        if self._known_paths is not None and paths != self._known_paths:
            self._invalidate_lineages()
            listing = True  # a deleted replica drops its cards from the listing
        self._known_paths = paths
        for key in set(self._cursors) - paths:
            self._cursors.pop(key, None)
            self._stamps.pop(key, None)
            self._racy.discard(key)
            self._identities.pop(key, None)
        for slug, path in sorted(boards.items()):
            if self._moved(path):
                self._drain(path, lambda tid, conn, slug=slug: self._local(slug, tid, conn))
        for path in replicas:
            if self._moved(path):
                listing = True
                self._drain(path, lambda tid, conn, slug=path.stem: self.store.emit_card(
                    slug, tid, (), key=None, trigger="replica_sync", by_id=True))
        for path in self._listing_sources():
            listing = self._moved(path) or listing
        # Local board commits alone never re-read the cross-gateway listing.
        if listing:
            self._remote_listing()

    def _invalidate_lineages(self) -> None:
        with self.store.db._read_ctx() as conn:
            rows = conn.execute("SELECT lineage FROM session_state").fetchall()
        for row in rows:
            self.store.emit_session(str(row[0]), "board_inventory")

    def _local(self, slug: str, task_id: str, conn: sqlite3.Connection) -> None:
        from hermes_cli.kanban_outcome_refresh import linked_chats

        try:
            chats = linked_chats(conn, task_id)
        except sqlite3.Error:
            chats = []
        self.store.emit_card(slug, task_id, chats)
        # An absent local ancestor is indexed without an owner until arrival.
        # Invalidate that placeholder only; collection still decides ownership,
        # so a same-ID local arrival cannot supply a foreign root's dependency.
        self.store.emit_card(slug, task_id, (), key=f"?/default/{slug}/{task_id}")

    def _drain(self, path: Path, emit: Callable[[str, sqlite3.Connection], None]) -> None:
        key = str(path)
        try:
            st = path.stat()
            identity = (st.st_dev, st.st_ino)
            if key in self._identities and self._identities[key] != identity:
                self._cursors.pop(key, None)
                self._invalidate_lineages()
            self._identities[key] = identity
            with closing(_open_ro(path)) as conn:
                if key not in self._cursors:  # first sight: start at the head; the first recompute reads it all
                    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM task_events").fetchone()
                    self._cursors[key] = int(row[0])
                    return
                rows = conn.execute("SELECT id, task_id FROM task_events WHERE id > ? ORDER BY id LIMIT ?",
                                    (self._cursors[key], MAX_EVENTS_PER_POLL)).fetchall()
                if rows:
                    self._cursors[key] = int(rows[-1][0])
                    if len(rows) == MAX_EVENTS_PER_POLL:
                        self._stamps.pop(key, None)
                        self._retry(0)  # finish the drain without another commit
                for tid in dict.fromkeys(str(r[1]) for r in rows):
                    emit(tid, conn)
        except (sqlite3.Error, OSError):
            self._stamps.pop(key, None)
            self._retry()
            logger.debug("session state: board %s unreadable", path, exc_info=True)

    def _remote_listing(self) -> None:
        try:
            cards = self._remote_cards()
        except Exception:  # health: allow BLE001 -- an unreadable listing retries on the next replica change
            self._listing_stale = True
            self._retry()
            logger.debug("session state: remote card listing unreadable", exc_info=True)
            return
        self._listing_stale = False
        by_session: dict[str, list] = {}
        for card in cards:
            sid = card.get("session") or card.get("session_id")
            if sid:
                by_session.setdefault(str(sid), []).append(
                    [card.get("key"), card.get("status"), card.get("stale"), card.get("synced_at"),
                     card.get("block_kind"), card.get("updated_at")])
        digests = {sid: _digest(sorted(rows, key=str)) for sid, rows in by_session.items()}
        previous, self._remote = self._remote, digests
        if previous is None:
            return
        for sid in sorted(set(previous) | set(digests)):
            if previous.get(sid) != digests.get(sid):
                self.store.emit_session(sid, "replica_sync")


def _replica_paths() -> list[Path]:
    from hermes_cli.kanban_board_replica_refs import _replica_paths as paths

    return paths()


def _remote_cards() -> list[dict]:
    from hermes_cli.kanban_session_activity import LISTED_STATUSES, _remote_cards as remote

    return remote(None, LISTED_STATUSES, True)


class StateWatcher(_Watched):
    """See the module doc. ``path`` is the store's own state.db."""

    def __init__(self, store: Any, path: Path) -> None:
        super().__init__()
        self.store, self.path = store, Path(path)
        self._message = None  # last seen messages.id
        self._outcome_at = None  # last seen sessions.outcome_at

    def __call__(self) -> None:
        from hermes_cli.aurora_sessions import is_aurora_primary_enabled
        if is_aurora_primary_enabled():
            return
        if not self._moved(self.path):
            return
        try:
            with closing(_open_ro(self.path)) as conn:
                head = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
                outcome = conn.execute("SELECT COALESCE(MAX(outcome_at), 0) FROM sessions").fetchone()[0]
                if self._message is None:
                    self._message, self._outcome_at = int(head), float(outcome or 0)
                    return
                touched = conn.execute(
                    "SELECT DISTINCT m.session_id, s.parent_session_id FROM messages m "
                    "LEFT JOIN sessions s ON s.id = m.session_id WHERE m.id > ? AND m.id <= ?",
                    (self._message, int(head))).fetchall()
                touched += conn.execute("SELECT id, parent_session_id FROM sessions WHERE outcome_at > ?",
                                        (self._outcome_at,)).fetchall()
                self._message, self._outcome_at = int(head), max(self._outcome_at, float(outcome or 0))
        except sqlite3.Error:
            self._stamps.pop(str(self.path), None)
            self._retry()
            logger.debug("session state: state.db unreadable", exc_info=True)
            return
        for sid, parent in touched:
            self.store.emit_session(sid, "turn")
            if parent:
                self.store.emit_session(parent, "subagent")


class ProcessWatcher:
    """See the module doc. Subscribes to ``registry``'s lifecycle wake; snapshots on the worker thread."""

    def __init__(self, store: Any, registry: Any = None) -> None:
        from tools.process_registry_events import subscribe

        if registry is None:
            from tools.process_registry import process_registry as registry
        self.store, self.registry = store, registry
        self._dirty = True
        self._digests: Optional[dict[str, str]] = None
        self.close = subscribe(registry, self._wake)

    def _wake(self) -> None:
        self._dirty = True
        self.store.invalidate_source(self)

    def _snapshot(self) -> dict[str, str]:
        rows: dict[str, list] = {}
        with self.registry._lock:
            sessions = [*self.registry._running.values(), *self.registry._finished.values()]
        for s in sessions:
            owner = getattr(s, "parent_session_id", "") or ""
            if owner:
                rows.setdefault(owner, []).append([s.id, bool(s.exited), s.exit_code])
        return {sid: _digest(sorted(items, key=str)) for sid, items in rows.items()}

    def __call__(self) -> None:
        if not self._dirty:
            return
        self._dirty = False
        current = self._snapshot()
        previous, self._digests = self._digests, current
        if previous is None:
            return
        for sid in sorted(set(previous) | set(current)):
            if previous.get(sid) != current.get(sid):
                self.store.emit_session(sid, "process")


class UserStepsWatcher(_Watched):
    """See the module doc. ``path`` is the profile's ``user-steps/actions.sqlite3``."""

    def __init__(self, store: Any, path: Path) -> None:
        super().__init__()
        self.store, self.path = store, Path(path)
        self._digests: Optional[dict[str, str]] = None

    def __call__(self) -> None:
        rows = None
        if os.environ.get("HERMES_AURORA_PRIMARY", "").strip().lower() in ("1", "true", "yes", "on"):
            try:
                from hermes_cli.aurora_sessions import aurora_cp_url, _aurora_cp_token
                import json, urllib.request
                url = f"{aurora_cp_url()}/v1/stores/pg-schema/user_steps/exec"
                headers = {"Content-Type": "application/json", "Accept": "application/json"}
                tok = _aurora_cp_token()
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
                body = json.dumps({
                    "read_only": True,
                    "statements": [{"sql": "SELECT session, namespace, id, revision, state, resolution FROM requests"}],
                }).encode("utf-8")
                req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                rows = (payload.get("results") or [{}])[0].get("rows", [])
            except Exception:
                self._retry()
                logger.debug("session state: Aurora user-steps store unreadable", exc_info=True)
                return
        if rows is None:
            if not self.path.is_file():
                # Absent means known-empty: when the store first appears, every request in it is new and is emitted
                # (a None baseline would swallow the first requests until an unrelated event or reconciliation).
                previous, self._digests = self._digests, {}
                for sid in previous or {}:
                    self.store.emit_session(sid, "user_steps")
                return
            if not self._moved(self.path):
                return
            try:
                with closing(_open_ro(self.path)) as conn:
                    rows = conn.execute("SELECT session, namespace, id, revision, state, resolution FROM requests"
                                        ).fetchall()
            except sqlite3.Error:
                self._stamps.pop(str(self.path), None)
                self._retry()
                logger.debug("session state: user-steps store unreadable", exc_info=True)
                return
        grouped: dict[str, list] = {}
        for session, *rest in rows:
            if session:
                grouped.setdefault(str(session), []).append([str(v) for v in rest])
        current = {sid: _digest(sorted(items)) for sid, items in grouped.items()}
        previous, self._digests = self._digests, current
        if previous is None:
            return
        for sid in sorted(set(previous) | set(current)):
            if previous.get(sid) != current.get(sid):
                self.store.emit_session(sid, "user_steps")


def install_watchers(store: Any, *, state_path: Path, user_steps_path: Optional[Path],
                     registry: Any = None) -> list[Any]:
    from hermes_session_state_native import board_coverage, lease

    watchers: list[Any] = []
    def own(source: Any, coverage: Callable[[], Any]) -> None:
        # Owned as each is armed: a later failure leaves every earlier lease to store.stop().
        owner = lease(store, source, coverage)
        watchers.append(owner)
        store._source_owners.append(owner)

    board = BoardWatcher(store)
    own(board, lambda: board_coverage(board))
    own(StateWatcher(store, state_path), lambda: ((state_path,), ()))
    try:
        process = ProcessWatcher(store, registry)
        watchers.append(process)
        store._source_owners.append(process)
        store.invalidate_source(process)
    except ImportError:
        logger.debug("session state: process registry unavailable", exc_info=True)
    if user_steps_path is not None:
        own(UserStepsWatcher(store, user_steps_path), lambda: ((user_steps_path,), ()))
    return watchers
