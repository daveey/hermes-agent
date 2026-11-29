"""SQLite connection lifecycle for the Kanban DB: open/configure, cross-process init and dispatch-tick locks, WAL checkpoints, corruption detection + quarantine + repair, additive migrations and the busy-retrying ``write_txn`` boundary.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

from hermes_cli import kanban_lockguard as _kanban_lockguard
from hermes_cli import kanban_local_status_wake as _local_status_wake
from hermes_cli import kanban_run_end_lease as _run_end_lease
from hermes_cli import kanban_schema_owner as _schema_owner
import contextlib
import json
import logging
import os
import random
import re
import secrets
import sys
import sqlite3
import threading
import time
from dataclasses import dataclass
from dataclasses import field
from agent.deadline import poll_until
from hermes_cli.sqlite_util import add_column_if_missing as _add_column_if_missing
from hermes_state_guard import ensure_kanban_test_isolation
from pathlib import Path
from typing import Any
from typing import Optional


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------

_INITIALIZED_PATHS: set[str] = set()
_INIT_LOCK = threading.RLock()
_COLD_PATH_LOCKS: dict[str, threading.RLock] = {}
_SQLITE_HEADER = b"SQLite format 3\x00"
DEFAULT_BUSY_TIMEOUT_MS = 120_000

# Cap on ``<db>.corrupt.<hash>.bak`` quarantines per board: content-addressing
# dedupes identical bytes, but mutating corruption mints a new fingerprint each
# time (one user hit 124). Oldest-by-mtime beyond the cap are pruned after each
# new backup.
_CORRUPT_BACKUP_RETENTION = 10
# The suffix ``_backup_corrupt_db`` mints (``.corrupt.<sha256[:16]>.bak``); only those rotate.
_CONTENT_ADDRESSED_BACKUP = re.compile(r"\.corrupt\.[0-9a-f]{16}\.bak")
# Bounded init-lock acquire: a bare blocking flock let a wedged holder block the
# dispatcher's next-tick connect forever. Poll non-blocking until the deadline,
# then proceed without the lock (in-process _INIT_LOCK + idempotent init backstop).
_INIT_LOCK_TIMEOUT_SECONDS = 10.0
_INIT_LOCK_POLL_SECONDS = 0.05


def _resolve_busy_timeout_ms() -> int:
    """Return the SQLite busy timeout for Kanban connections. Kanban is the
    shared cross-profile dispatch bus, so worker stampedes are expected; a
    long timeout lets WAL serialize writers instead of surfacing transient
    ``database is locked`` failures."""
    return _kb._env_int("HERMES_KANBAN_BUSY_TIMEOUT_MS", DEFAULT_BUSY_TIMEOUT_MS, minimum=1)


def _sqlite_connect(path: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open a Kanban SQLite connection via ``connect_tracked``: while registered,
    byte-level probes of the file are refused because an ``open()``/``close()``
    would cancel this process's POSIX advisory locks (see ``sqlite_safe_read``).
    ``check_same_thread=False`` only for kept readers (``kanban_kept_reader``): generation
    recovery must be able to close an idle one from another thread."""
    from hermes_cli.kanban_dispatch_owner import connect_with_identity

    busy_timeout_ms = _resolve_busy_timeout_ms()
    conn = connect_with_identity(
        path,
        isolation_level=None,
        timeout=busy_timeout_ms / 1000.0,
        check_same_thread=check_same_thread,
    )
    try:
        # Explicit PRAGMA (besides connect(timeout=)) so it is observable and
        # survives wrapper changes; PRAGMA assignments can't bind parameters.
        conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        from hermes_cli.kanban_containment_connections import register
        register(conn)
        from hermes_cli.kanban_sync_writer_gate import register as register_writer
        register_writer(conn)
    except BaseException:
        # A half-open connection would leak its fd AND leave a stale entry in the
        # connect_tracked registry (cleared only on close), permanently blocking
        # byte-level probes of this file.
        with contextlib.suppress(Exception):
            conn.close()
        raise
    return conn


def _try_lock_nb(handle) -> bool:
    """One non-blocking exclusive lock attempt on ``handle``; False when held elsewhere.
    Windows: 1-byte ``msvcrt.locking`` range at offset 0; POSIX: ``flock``."""
    if _kb._IS_WINDOWS:
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def _unlock(handle) -> None:
    """Release a lock taken by :func:`_try_lock_nb` (same byte range / flock)."""
    if _kb._IS_WINDOWS:
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _cross_process_init_lock(path: Path):
    """Serialize first-connect WAL/schema/integrity setup across processes.

    ``_INIT_LOCK`` only covers one process's threads; a dispatcher burst has
    many worker processes hit a fresh/legacy board with empty
    ``_INITIALIZED_PATHS`` caches. Post-init usage stays concurrent under WAL.

    **Bounded** acquire: a blocking ``flock`` let one stalled/stale holder hang
    every ``connect()`` (the gateway dispatcher's next tick included) with no
    traceback. After the deadline we WARN and proceed WITHOUT the lock — safe
    because ``_INIT_LOCK`` still serializes same-process threads and init is
    idempotent: two racing first-inits mean redundant work, not corruption.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".init.lock")
    handle = lock_path.open("a+b")
    acquired = False
    try:
        def _try_lock() -> bool:
            try:
                return _try_lock_nb(handle)
            except OSError:
                return False

        acquired = poll_until(_try_lock, _INIT_LOCK_TIMEOUT_SECONDS, _INIT_LOCK_POLL_SECONDS)
        if not acquired:
            _kb._log.warning(
                "kanban init lock for %s not acquired within %.0fs — proceeding "
                "without the cross-process lock (in-process lock + idempotent "
                "init are the correctness backstop). A stuck holder is no longer "
                "able to block this connect indefinitely (#36644).",
                lock_path, _INIT_LOCK_TIMEOUT_SECONDS,
            )
        yield
    finally:
        try:
            if acquired:
                _unlock(handle)
        finally:
            handle.close()


@contextlib.contextmanager
def _dispatch_tick_lock(db_path: Path, *, create_parent: bool = True):
    """Non-blocking single-writer guard around one dispatcher tick; yields
    ``True`` if this process holds the board's ``.dispatch.lock``, else
    ``False`` (caller skips the tick).

    Two dispatchers (e.g. an orphan gateway escaping its service cgroup) both
    pass ``busy_timeout`` and race on WAL frames — the root cause of
    multi-writer corruption; this is defense-in-depth behind
    ``_guard_supervised_gateway_conflict``. Non-blocking on purpose: the
    gateway's async watcher must never stall; the loser retries next interval.
    An unavailable lock refuses the tick (yields ``False``).

    Motivation (issue #35240): a ``hermes gateway run --replace`` / ``gateway restart`` invoked from a shell
    on a systemd/launchd host can leave an orphan gateway whose dispatcher escapes the service cgroup,
    survives ``systemctl restart``, and becomes a *second* long-lived writer on the same ``kanban.db``. The
    startup guard (``_guard_supervised_gateway_conflict``) blocks the common way an orphan is born, but this
    lock is the defense-in-depth that prevents two dispatchers from ever writing concurrently *regardless of
    how the second one got there*.
    """
    lock_path = db_path.with_name(db_path.name + ".dispatch.lock")
    handle = None
    acquired = False
    try:
        if create_parent:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+b")
        try:
            acquired = _try_lock_nb(handle)
        except (OSError, AttributeError):
            acquired = False
    except OSError:
        # A failed lock is not permission to dispatch or change ownership.
        acquired = False
        handle = None
    try:
        # Archive/delete may have moved this lock after open but before flock.
        # An acquired obsolete inode does not serialize work on its replacement.
        current = False
        if acquired:
            try:
                current = os.path.samestat(os.fstat(handle.fileno()), lock_path.stat())
            except OSError:
                current = False
        yield acquired and current
    finally:
        if handle is not None:
            try:
                if acquired:
                    _unlock(handle)
            except (OSError, AttributeError):
                pass
            finally:
                handle.close()


# Periodic explicit WAL checkpoint from the dispatcher tick: a passive
# autocheckpoint can be starved on a busy multi-process board (any open reader
# snapshot blocks the WAL reset), letting -wal grow between gateway restarts.
# PASSIVE, not TRUNCATE (same fix class as state.db): the dispatch flock only
# makes this the sole *dispatcher* — CLI kanban commands in other processes
# write to the same board without it, so a TRUNCATE would race live writers.
# PASSIVE never takes the exclusive checkpoint lock; WAL size is bounded by
# ``journal_size_limit`` (set at connection init) on the writer's natural
# post-checkpoint reset. Best-effort, keyed per resolved DB path.
# Once per coarse interval the dispatcher issues an explicit ``wal_checkpoint(PASSIVE)``. Best-effort: a
# busy/locked checkpoint is logged at DEBUG and retried next interval. See #44795, #45383, #80255.
_WAL_CHECKPOINT_INTERVAL_SECONDS = 300.0
_LAST_WAL_CHECKPOINT: dict[str, float] = {}
_WAL_CHECKPOINT_LOCK = threading.Lock()


def _maybe_checkpoint_wal(conn: sqlite3.Connection, db_path: Path) -> None:
    """``PRAGMA wal_checkpoint(PASSIVE)`` at most once per interval per board,
    from the dispatcher tick under the dispatch lock. Never raises: pure
    hygiene, must not fail a tick."""
    try:
        key = str(db_path.resolve())
    except OSError:
        key = str(db_path)
    now = time.monotonic()
    with _WAL_CHECKPOINT_LOCK:
        last = _LAST_WAL_CHECKPOINT.get(key)
        if last is not None and (now - last) < _WAL_CHECKPOINT_INTERVAL_SECONDS:
            return
        # Claim the slot first so concurrent same-process ticks don't
        # double-checkpoint on the boundary.
        _LAST_WAL_CHECKPOINT[key] = now
    try:
        row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        _kb._log.debug(
            "kanban WAL checkpoint (PASSIVE) on %s -> %s "
            "(busy, wal_frames, checkpointed_frames)",
            key, tuple(row) if row is not None else None,
        )
    except sqlite3.Error as exc:
        _kb._log.debug("kanban WAL checkpoint on %s skipped: %s", key, exc)


def _looks_like_tls_record_at(data: bytes, offset: int) -> bool:
    """Return True for a TLS record header at ``data[offset:]``."""
    if len(data) < offset + 5:
        return False
    content_type, major, minor = data[offset], data[offset + 1], data[offset + 2]
    length = int.from_bytes(data[offset + 3:offset + 5], "big")
    return (
        content_type in {0x14, 0x15, 0x16, 0x17}
        and major == 0x03
        and minor in {0x00, 0x01, 0x02, 0x03, 0x04}
        and 0 < length <= 18432
    )


def _validate_sqlite_header(path: Path) -> None:
    """Fail early with an actionable error for non-SQLite Kanban DB files.
    ``sqlite3.connect()`` creates missing and zero-byte files, so those pass;
    non-empty files must carry the SQLite header, so a corrupt page 0 isn't
    collapsed into a generic PRAGMA error and the gateway's corrupt-board
    handling can identify the board by fingerprint."""
    try:
        if path.stat().st_size == 0:
            return
    except OSError:
        return
    # Byte-level probe through a cached, never-closed fd: an open()/close()
    # here would cancel this process's POSIX locks on a live board even when
    # the connection registry sees nothing (untracked read-only caches).
    from hermes_cli.sqlite_safe_read import read_header_lock_safe

    head = read_header_lock_safe(path, length=64)
    if head is None or head.startswith(_SQLITE_HEADER):
        return
    signature = ""
    if head.startswith(b"SQLit") and _looks_like_tls_record_at(head, 5):
        signature = " (TLS record header detected at byte offset 5)"
    elif _looks_like_tls_record_at(head, 0):
        signature = " (TLS record header detected at byte offset 0)"
    raise sqlite3.DatabaseError(
        "file is not a database: invalid SQLite header for "
        f"{path}{signature}; first_32={head[:32].hex(' ')}"
    )


class KanbanDbCorruptError(RuntimeError):
    """Raised when an existing kanban DB file fails integrity checks — a
    fail-closed guard against silently recreating a corrupt board (which would
    destroy the user's tasks). Carries the path and the backup made first."""

    def __init__(self, db_path: Path, backup_path: Optional[Path], reason: str):
        self.db_path = db_path
        self.backup_path = backup_path
        self.reason = reason
        super().__init__(
            f"Refusing to open corrupt kanban DB at {db_path}: {reason}. "
            f"Original preserved; backup at {_backup_label(backup_path)}."
        )


def _backup_label(backup_path: Optional[Path]) -> str:
    return str(backup_path) if backup_path is not None else "<backup failed>"


def _prune_corrupt_backups(parent: Path, base_name: str, keep: Optional[Path] = None) -> None:
    """Keep only the ``_CORRUPT_BACKUP_RETENTION`` newest (by mtime)
    ``<db>.corrupt.<hash>.bak`` files plus their ``-wal``/``-shm`` copies.
    ``keep`` (the just-created backup) is never pruned regardless of mtime —
    ``shutil.copy2`` preserves the source timestamp, which may be older than
    existing backups. Best-effort: prune failures never mask the corruption
    error the caller is about to raise."""
    try:
        # Only the guard's own content-addressed copies (``corrupt.<16 hex>.bak``) rotate: a burst of
        # quarantines (14 in one minute on the hub, 2026-10-28) must not delete a manual forensic copy
        # (``corrupt.manual-<ts>.bak``) or the first damaged original along with the newer duplicates.
        backups = [
            candidate
            for candidate in parent.glob(f"{base_name}.corrupt.*.bak")
            if candidate.is_file() and candidate != keep
            and _CONTENT_ADDRESSED_BACKUP.fullmatch(candidate.name[len(base_name):])
        ]
    except OSError:
        return
    budget = max(_CORRUPT_BACKUP_RETENTION - (1 if keep is not None else 0), 0)
    if len(backups) <= budget:
        return

    def _mtime(item: Path) -> float:
        try:
            return item.stat().st_mtime
        except OSError:
            return 0.0

    backups.sort(key=_mtime, reverse=True)
    for stale in backups[budget:]:
        for victim in (stale, stale.with_name(stale.name + "-wal"), stale.with_name(stale.name + "-shm")):
            with contextlib.suppress(OSError):
                victim.unlink(missing_ok=True)


def _backup_corrupt_db(path: Path) -> Optional[Path]:
    """Copy a corrupt DB (and WAL/SHM sidecars) to a content-addressed backup.
    The name is deterministic in the main DB's sha256, so repeated quarantines
    of the same bytes reuse one backup while changed bytes get a separate one.
    Returns the main backup path, or ``None`` if the copy failed (the caller
    still raises loudly). Writes are confined to the DB's parent directory:
    the basename derives only from ``path.name`` + content hash."""
    # Pin the resolved parent (``resolve()`` collapses ``..`` and symlinks); we
    # only ever write inside it.
    resolved = path.resolve()
    parent = resolved.parent
    base_name = resolved.name  # basename only
    # Fingerprinting and copying read the live file AND its -wal/-shm. A plain
    # open()/close() of any of them cancels every POSIX lock this process holds
    # on the board (including connections the registry cannot see); a sibling's
    # close then takes EXCLUSIVE and unlinks -wal/-shm, stranding this process
    # on a deleted WAL generation. The main file is read by pread from a cached
    # fd that is never closed while its inode is linked, so it is safe with
    # connections open. The -wal/-shm are copied by a child process instead: no
    # in-process fd on them can then outlive their generation (a pinned deleted
    # sidecar reads as "stranded" to /proc watchdogs that restart the unit).
    from hermes_cli.sqlite_safe_read import (
        copy_file_lock_safe, copy_file_out_of_process, sha256_lock_safe,
    )

    fingerprint = sha256_lock_safe(resolved)
    if fingerprint is None:
        return None
    candidate = parent / f"{base_name}.corrupt.{fingerprint[:16]}.bak"
    # Defensive: candidate must still be inside parent after construction.
    if candidate.parent != parent:
        return None
    if not candidate.exists():
        if not copy_file_lock_safe(resolved, candidate):
            with contextlib.suppress(OSError):
                candidate.unlink(missing_ok=True)
            return None
        # A NEW backup landed — enforce the retention cap so mutating-corruption
        # loops can't accumulate quarantines forever.
        _prune_corrupt_backups(parent, base_name, keep=candidate)
    for suffix in ("-wal", "-shm"):
        sidecar = parent / (base_name + suffix)
        sidecar_backup = parent / (candidate.name + suffix)
        if (
            sidecar.parent != parent or not sidecar.exists()
            or sidecar_backup.parent != parent or sidecar_backup.exists()
        ):
            continue
        copy_file_out_of_process(sidecar, sidecar_backup)
    return candidate


# Repairable integrity_check error classes — both *index-scoped*: the table
# b-tree is intact and REINDEX rebuilds the index losslessly. The index name is
# parsed generically (no hardcoded list). Anything else (page corruption,
# "malformed", freelist damage, …) keeps the fail-closed behavior.
_REPAIRABLE_INDEX_ERROR_PATTERNS = (
    re.compile(r"^wrong # of entries in index (?P<index>.+)$"),
    re.compile(r"^row \d+ missing from index (?P<index>.+)$"),
)


def _integrity_messages_ok(messages: list[str]) -> bool:
    """True iff ``PRAGMA integrity_check`` output is the single ``ok`` row."""
    return len(messages) == 1 and messages[0].strip().lower() == "ok"


def _run_integrity_check(conn: sqlite3.Connection) -> list[str]:
    """Return all ``PRAGMA integrity_check`` message rows as strings."""
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    return [str(row[0]) for row in rows if row is not None and row[0] is not None]


# SQLite primary result codes that describe the environment, not the file:
# BUSY, LOCKED, NOMEM, IOERR (every SQLITE_IOERR_* extended code), FULL,
# CANTOPEN, PROTOCOL. They are retried and never quarantine a board.
_TRANSIENT_SQLITE_PRIMARY_CODES = frozenset({5, 6, 7, 10, 13, 14, 15})
_TRANSIENT_MESSAGE_MARKERS = (
    "disk i/o error", "database is locked", "database is busy",
    "unable to open database file", "database or disk is full",
)
_PROBE_TRANSIENT_RETRIES = 3
_PROBE_TRANSIENT_BACKOFF_SECONDS = (0.05, 0.25)


def _is_transient_sqlite_error(exc: BaseException) -> bool:
    """True for SQLITE_IOERR*/BUSY/LOCKED/CANTOPEN/FULL/NOMEM/PROTOCOL failures,
    whatever exception class the driver raised them as."""
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 0xFF) in _TRANSIENT_SQLITE_PRIMARY_CODES
    message = str(exc).lower()
    return any(marker in message for marker in _TRANSIENT_MESSAGE_MARKERS)


class KanbanDbUnreliableViewError(sqlite3.OperationalError):
    """This process cannot get a trustworthy view of an existing kanban DB: it is
    stranded on a deleted WAL/SHM generation, or its integrity probe disagrees
    with an independent process. Transient and NOT corruption: the board is
    never quarantined for it, and the next ``connect()`` re-evaluates."""


def _stranded_sidecars(resolved: Path) -> list[str]:
    """Sidecars (``-wal``/``-shm``) of ``resolved`` that THIS process still holds
    open but that the path no longer names (unlinked or replaced by a sibling's
    close). Connections here are attached to a dead generation: their reads mix
    a stale WAL with a newer main file and their writes never reach the board.
    Linux ``/proc`` only; empty elsewhere. Lock-safe reader fds are skipped."""
    fd_dir = Path("/proc/self/fd")
    try:
        names = os.listdir(fd_dir)
    except OSError:
        return []
    from hermes_cli.sqlite_safe_read import lock_safe_fds

    skip = lock_safe_fds()
    watched = {str(resolved) + "-wal", str(resolved) + "-shm"}
    stranded: set[str] = set()
    for name in names:
        if not name.isdigit() or int(name) in skip:
            continue
        try:
            target = os.readlink(fd_dir / name)
        except OSError:
            continue
        deleted = target.endswith(" (deleted)")
        base = target[: -len(" (deleted)")] if deleted else target
        if base not in watched:
            continue
        if deleted:
            stranded.add(base)
            continue
        try:
            held = os.stat(fd_dir / name)
            current = os.stat(base)
        except OSError:
            stranded.add(base)
            continue
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
            stranded.add(base)
    return sorted(stranded)


_INDEPENDENT_CHECK_SCRIPT = (
    "import json, sqlite3, sys\n"
    "try:\n"
    "    c = sqlite3.connect(sys.argv[1], uri=True, timeout=30)\n"
    "    rows = [str(r[0]) for r in c.execute('PRAGMA integrity_check').fetchall() if r and r[0] is not None]\n"
    "    print(json.dumps({'status': 'messages', 'messages': rows}))\n"
    "except sqlite3.DatabaseError as e:\n"
    "    transient = type(e) is sqlite3.OperationalError\n"
    "    print(json.dumps({'status': 'transient' if transient else 'corrupt', 'error': str(e)}))\n"
)
_INDEPENDENT_CHECK_TIMEOUT_SECONDS = 180.0


def _independent_integrity(resolved: Path) -> tuple[str, list[str]]:
    """Integrity verdict from a FRESH process (its own fds and locks, so an
    in-process stranded generation cannot colour it), opened read-only.
    ``(status, detail)``: ``("messages", rows)`` | ``("corrupt", [error])`` |
    ``("unknown", [why])`` when the child could not give a verdict."""
    import subprocess

    try:
        done = subprocess.run(
            [sys.executable, "-I", "-c", _INDEPENDENT_CHECK_SCRIPT, resolved.as_uri() + "?mode=ro"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_INDEPENDENT_CHECK_TIMEOUT_SECONDS, check=False,
        )
        verdict = json.loads(done.stdout.strip().splitlines()[-1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
        return "unknown", [f"independent integrity check unavailable: {exc}"]
    status = verdict.get("status")
    if status == "messages":
        return "messages", [str(m) for m in verdict.get("messages") or []]
    if status == "corrupt":
        return "corrupt", [str(verdict.get("error"))]
    return "unknown", [str(verdict.get("error") or "independent check inconclusive")]


def _confirm_corruption(resolved: Path, messages: Optional[list[str]], reason: str) -> tuple[Optional[list[str]], str]:
    """Gate every quarantine/repair on a failure that is real, not an artefact
    of THIS process's view. Raises :class:`KanbanDbUnreliableViewError` when the
    process is stranded on a deleted WAL generation or an independent process
    finds the file healthy/unreadable-for-transient-reasons; otherwise returns
    the independently confirmed ``(messages, reason)``."""
    stranded = _stranded_sidecars(resolved)
    if stranded:
        _kb._log.error(
            "kanban DB %s: integrity probe failed (%s) but this process holds deleted WAL/SHM "
            "generation(s) %s — its view is stale, the board is NOT corrupt and was not "
            "quarantined. Restart this process so it reopens the live generation.",
            resolved, reason, ", ".join(stranded),
        )
        raise KanbanDbUnreliableViewError(
            f"kanban DB {resolved.name}: this process is attached to a deleted WAL/SHM generation "
            f"({', '.join(Path(s).name for s in stranded)}); restart it (not corruption)"
        )
    status, detail = _independent_integrity(resolved)
    if status == "messages" and not _integrity_messages_ok(detail):
        return detail, f"integrity_check returned {detail[0] if detail else '<no row>'!r}"
    if status == "corrupt":
        return None, f"sqlite refused to open file: {detail[0]}"
    _kb._log.warning(
        "kanban DB %s: in-process probe failed (%s) but an independent process reports %s %s; "
        "treating as a transient view problem, not quarantining.",
        resolved, reason, status, detail[:1],
    )
    raise KanbanDbUnreliableViewError(
        f"kanban DB {resolved.name}: integrity probe disagrees with an independent process; "
        "transient, not quarantined"
    )


def _probe_integrity(path: Path) -> list[str]:
    """Open ``path`` read/write (so SQLite can recover/checkpoint a healthy WAL
    / hot-journal DB before we judge it) and return ``integrity_check``
    messages. Transient errors (SQLITE_IOERR*/BUSY/LOCKED/...) are retried with
    a short backoff and then propagate raw — never corruption."""
    for attempt in range(_PROBE_TRANSIENT_RETRIES):
        try:
            probe = _sqlite_connect(path)
            try:
                return _run_integrity_check(probe)
            finally:
                probe.close()
        except sqlite3.Error as exc:
            if not _is_transient_sqlite_error(exc) or attempt == _PROBE_TRANSIENT_RETRIES - 1:
                raise
            time.sleep(_PROBE_TRANSIENT_BACKOFF_SECONDS[min(attempt, len(_PROBE_TRANSIENT_BACKOFF_SECONDS) - 1)])
    raise AssertionError("unreachable")  # pragma: no cover


def _repairable_index_names(messages: list[str]) -> Optional[list[str]]:
    """Distinct index names iff EVERY message is index-repairable, else ``None``
    (caller fails closed; also ``None`` for no messages). First-appearance
    order is preserved so the REINDEX pass is deterministic."""
    names: list[str] = []
    for raw in messages:
        message = (raw or "").strip()
        if not message:
            continue
        for pattern in _REPAIRABLE_INDEX_ERROR_PATTERNS:
            match = pattern.match(message)
            if match:
                break
        else:
            return None
        name = match.group("index").strip()
        if name and name not in names:
            names.append(name)
    return names or None


def _attempt_index_reindex_repair(path: Path, index_names: list[str]) -> tuple[bool, list[str]]:
    """REINDEX the named indexes (per-index first; bare ``REINDEX`` fallback if
    a parsed name is an internal/auto index), then re-run integrity_check.
    Returns ``(clean, post_repair_messages)``; never raises. Callers must hold
    the board's cross-process init flock so nothing connects mid-repair."""
    try:
        conn = _sqlite_connect(path)
    except sqlite3.Error as exc:
        return False, [f"could not reopen for REINDEX: {exc}"]
    try:
        try:
            for name in index_names:
                escaped = name.replace('"', '""')
                conn.execute(f'REINDEX "{escaped}"')
        except sqlite3.Error:
            # Per-index rebuild failed — bare REINDEX rebuilds every index.
            conn.execute("REINDEX")
        messages = _run_integrity_check(conn)
    except sqlite3.Error as exc:
        return False, [f"REINDEX failed: {exc}"]
    finally:
        conn.close()
    return _integrity_messages_ok(messages), messages


def _missing_or_empty(resolved: Path) -> bool:
    """True for a missing / zero-byte / unstat-able DB file — nothing to probe."""
    try:
        return not resolved.exists() or resolved.stat().st_size == 0
    except OSError:
        return True


def _probe_for_corruption(resolved: Path) -> tuple[Optional[list[str]], Optional[str]]:
    """``(messages, reason)`` from an integrity probe; ``reason`` is ``None``
    when healthy and ``messages`` is ``None`` when sqlite refused to open the
    file at all. ``OperationalError`` (lock/busy) is NOT corruption and
    propagates raw so a locked healthy DB is never quarantined."""
    try:
        messages = _probe_integrity(resolved)
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError as exc:
        if _is_transient_sqlite_error(exc):
            raise
        return None, f"sqlite refused to open file: {exc}"
    if _integrity_messages_ok(messages):
        return messages, None
    return messages, f"integrity_check returned {messages[0] if messages else '<no row>'!r}"


def _guard_existing_db_is_healthy(path: Path) -> None:
    """Run ``PRAGMA integrity_check`` on an existing non-empty DB file.

    Narrow auto-repair when the failure is ONLY index-scoped (table b-trees
    intact): content-addressed corrupt backup FIRST, REINDEX under the
    caller-held init flock, re-check, proceed only if clean. Anything else
    (page corruption, ``malformed``, unclean re-check) fails closed: back up
    the file + sidecars and raise :class:`KanbanDbCorruptError` so callers
    never recreate the schema on top of a damaged DB. ``OperationalError``
    (lock/busy) is NOT corruption and propagates raw (no spurious backup).
    No-op for missing / zero-byte files and paths already proven healthy this
    process. All writes are confined to the resolved path's parent.
    """
    try:
        resolved = path.resolve()
    except OSError:
        return
    if _missing_or_empty(resolved) or str(resolved) in _INITIALIZED_PATHS:
        return
    messages, reason = _probe_for_corruption(resolved)
    if reason is None:
        return
    # The probe ran in THIS process, whose view can be stale (deleted WAL/SHM
    # generation after a sibling's close). Only an independently confirmed failure
    # may quarantine or REINDEX the board.
    messages, reason = _confirm_corruption(resolved, messages, reason)
    # Quarantine FIRST — both the repair and fail-closed paths preserve the
    # pre-touch bytes before anything mutates the file.
    backup = _backup_corrupt_db(resolved)
    index_names = _repairable_index_names(messages or [])
    if index_names:
        _kb._log.warning(
            "kanban DB %s failed integrity_check with index-only errors "
            "(%s); pre-repair backup at %s — attempting REINDEX auto-repair.",
            resolved, ", ".join(index_names), _backup_label(backup),
        )
        repaired, post = _attempt_index_reindex_repair(resolved, index_names)
        if repaired:
            _kb._log.warning(
                "kanban DB %s auto-repaired via REINDEX (%s); "
                "integrity_check now clean. Pre-repair copy kept at %s.",
                resolved, ", ".join(index_names), _backup_label(backup),
            )
            return
        reason = (
            f"{reason}; REINDEX auto-repair attempted but integrity_check "
            f"still returned {post[0] if post else '<no row>'!r}"
        )
    raise KanbanDbCorruptError(resolved, backup, reason)


@dataclass
class RepairResult:
    """Outcome of :func:`repair_db`. ``status``: ``"ok"`` (already clean),
    ``"repaired"`` (index-only errors, REINDEX applied, re-check clean;
    ``backup_path`` is the pre-repair copy), ``"corrupt"`` (non-index error
    class, or re-check still dirty), ``"missing"`` (no / zero-byte file)."""

    status: str
    db_path: Path
    messages: list[str] = field(default_factory=list)
    post_repair_messages: list[str] = field(default_factory=list)
    backup_path: Optional[Path] = None
    reindexed: list[str] = field(default_factory=list)


def repair_db(db_path: Optional[Path] = None, *, board: Optional[str] = None) -> RepairResult:
    """Probe a kanban DB and apply the narrow index-REINDEX repair if needed.
    Same policy as :func:`_guard_existing_db_is_healthy` (quarantine BEFORE
    any mutation; REINDEX under the init flock; anything non-index stays
    corrupt), but returns a :class:`RepairResult` instead of raising so
    ``hermes kanban repair`` can pick its exit code. ``OperationalError``
    (locked/busy) still propagates raw: a locked healthy DB must not be
    quarantined."""
    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if _missing_or_empty(resolved):
        return RepairResult(status="missing", db_path=resolved)

    with _cross_process_init_lock(resolved):
        messages, reason = _probe_for_corruption(resolved)
        if reason is not None:
            messages, reason = _confirm_corruption(resolved, messages, reason)
        if messages is None:
            # Same quarantine the connect-time guard takes when sqlite
            # refuses to open the file at all.
            return RepairResult(
                status="corrupt", db_path=resolved, messages=[str(reason)],
                backup_path=_backup_corrupt_db(resolved),
            )
        if reason is None:
            return RepairResult(status="ok", db_path=resolved, messages=messages)

        # Quarantine FIRST — identical policy to the connect-time guard.
        backup = _backup_corrupt_db(resolved)
        index_names = _repairable_index_names(messages)
        if not index_names:
            return RepairResult(status="corrupt", db_path=resolved, messages=messages, backup_path=backup)
        repaired, post = _attempt_index_reindex_repair(resolved, index_names)
        # The file changed on disk; force the next connect() in this process
        # to re-probe instead of trusting the stale healthy-path cache.
        with _INIT_LOCK:
            _INITIALIZED_PATHS.discard(str(resolved))
        return RepairResult(
            status="repaired" if repaired else "corrupt",
            db_path=resolved,
            messages=messages,
            post_repair_messages=post,
            backup_path=backup,
            reindexed=index_names,
        )


def _schema_is_present(conn: sqlite3.Connection) -> bool:
    """Whether an open connection actually sees the kanban schema. ``tasks`` is
    the sentinel (SCHEMA_SQL always creates it; SQLite loses tables
    all-or-nothing), so one ``sqlite_master`` lookup on the resident page 1
    suffices — cheap by design, it runs on every steady-state connect()."""
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks' LIMIT 1"
        ).fetchone()
    except sqlite3.DatabaseError:
        # Unreadable schema table is not this guard's call — the full init
        # path's header/integrity probes classify and quarantine it.
        return False
    return row is not None


def _open_configured(path: Path, under_lock, *, check_same_thread: bool = True) -> tuple[sqlite3.Connection, Any]:
    """Open ``path`` with the kanban PRAGMA set, then run ``under_lock(conn)``.
    WAL activation and ``under_lock`` share the ``_INIT_LOCK`` critical section:
    WAL setup can take an exclusive lock while SQLite creates sidecars for a
    fresh DB, and concurrent gateway startup threads must not race before
    ``_INITIALIZED_PATHS`` is populated. Closed if anything raises."""
    from hermes_cli import kanban_sync_cpu as _sync_cpu
    conn = _sqlite_connect(path, check_same_thread=check_same_thread)
    try:
        conn.row_factory = sqlite3.Row
        conn.text_factory = _kb._lossy_text
        with _INIT_LOCK:
            # WAL doesn't work on network filesystems; the helper falls back to
            # DELETE with one ERROR log (see hermes_state_wal._WAL_INCOMPAT_MARKERS).
            from hermes_state_wal import apply_wal_with_fallback
            _sync_cpu.mark("acq.wal", apply_wal_with_fallback, conn, db_label=f"kanban.db ({path.name})")
            # A fresh board only becomes WAL here: (re)apply the OFD lock guard now, so a stray
            # in-process close can't strand this handle on a deleted generation. [daveey]
            _sync_cpu.mark("acq.guard2", _kanban_lockguard.guard, conn)
            # FULL (not NORMAL): fsync before each checkpoint to narrow the
            # crash window that can leave a b-tree page header torn.
            _sync_cpu.mark("acq.pragmas", _configure_pragmas, conn)
            out = under_lock(conn)
    except Exception:
        conn.close()
        raise
    return conn, out


def _configure_pragmas(conn):
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA wal_autocheckpoint=100")
    # Bound the WAL file: the periodic explicit checkpoint is PASSIVE
    # (never truncates), so SQLite trims -wal to this limit on the
    # writer's natural post-checkpoint reset.
    conn.execute("PRAGMA journal_size_limit=8388608")
    conn.execute("PRAGMA foreign_keys=ON")
    # Zero freed pages so a later torn write can't expose stale cells.
    conn.execute("PRAGMA secure_delete=ON")
    # Surface corrupt cells as read errors instead of silent wrong data.
    conn.execute("PRAGMA cell_size_check=ON")


def _refuse_dead_board_resurrection(path: Path, board: Optional[str]) -> None:
    """Refuse to create a fresh DB for a board that is not live.

    ``board=None`` (or ``default``) is unaffected — except that a None board
    can still *resolve* through the current-board context (``--board`` scope,
    ``HERMES_KANBAN_BOARD``, the ``current`` file) to a named board dir; an
    ``archived`` tombstone in that dir gets the same refusal. For any other
    slug whose DB file does not exist yet, opening it would mkdir the board
    directory and leave an empty DB-only stub — exactly how archived boards
    (moved to ``_archived/`` with an ``archived`` tombstone ``board.json``) and
    hard-deleted boards (no directory left at all) used to reappear as empty
    active boards via stale dashboard/gateway read paths (#43243). Creation
    is the job of :func:`kanban_db.create_board` (which writes the metadata
    first); read paths get an actionable error instead of a resurrected board.
    """
    if path.exists():
        return  # existing DB: a plain open, never a resurrection
    if board is None:
        # Default-DB and env-pinned paths never sit under a board dir, so a
        # board.json here means the current-board context resolved to that
        # board's dir; refuse only the archived case (a fresh home has no
        # board.json next to its kanban.db, so creation still self-heals).
        tombstone = path.parent / "board.json"
        if tombstone.exists():
            import json
            try:
                raw = json.loads(tombstone.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                return
            if isinstance(raw, dict) and raw.get("archived"):
                raise ValueError(
                    f"kanban board {path.parent.name!r} is archived; "
                    "refusing to recreate its database"
                )
        return
    try:
        slug = _kb._normalize_board_slug(board)
    except ValueError:
        return  # malformed slug: let the later open surface the error
    if not slug or slug == _kb.DEFAULT_BOARD:
        return
    meta = _kb.read_board_metadata(slug)
    if meta.get("archived"):
        raise ValueError(f"kanban board {slug!r} is archived; refusing to recreate its database")
    if not _kb.board_metadata_path(slug).exists():
        raise ValueError(f"kanban board {slug!r} does not exist; create it with `hermes kanban boards create {slug}`")


def _ensure_activity_revision(conn: sqlite3.Connection, resolved: str) -> None:
    """Content revision for the session-list annotation's caches (``kanban_activity_revision``). Display-only: a
    failure leaves the readers on their stat fallback and never fails the open. [daveey]"""
    from hermes_cli import kanban_activity_revision as rev
    try:
        rev.ensure_revision(conn, rev.tables_for(resolved))
    except sqlite3.Error as exc:
        _kb._log.warning("kanban activity revision not installed on %s (%s); annotation caches stay stat-keyed",
                         resolved, exc)
    from hermes_cli import kanban_notify_revision as notify_rev
    try:
        notify_rev.ensure_revision(conn)
    except sqlite3.Error as exc:
        _kb._log.warning("kanban notify revision not installed on %s (%s); notification reads stay literal",
                         resolved, exc)
    from hermes_cli import kanban_annotation_revision as annotation_rev
    try:
        annotation_rev.ensure_revisions(conn)
    except sqlite3.Error as exc:
        _kb._log.warning("kanban annotation part revisions not installed on %s (%s); holder reads stay fresh",
                         resolved, exc)


def _db_file_identity(path: Path) -> Optional[tuple[int, int]]:
    """Identity only: ordinary WAL commits do not invalidate a checked snapshot."""
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino) if st.st_size else None
    except OSError:
        return None


def _healthy_preprobe_identity(path: Path) -> Optional[tuple[int, int]]:
    """Fresh structural probe plus a bounded shared full-index verdict.

    No repair/quarantine here. Any suspicion returns to the existing locked,
    independently confirmed guard. The old hot-patch marker is never consumed.
    """
    from hermes_cli import kanban_integrity_cache as cache

    identity = _db_file_identity(path)
    if identity is None:
        return None
    resolved = path.resolve()
    if _stranded_sidecars(resolved):
        return None
    started = time.time()
    if cache.recent(resolved, identity):
        # Even a forged/stale scheduling hint cannot suppress a fresh structural
        # scan. This marker does not claim the current snapshot is fully checked.
        probe = _sqlite_connect(path)
        try:
            messages = [str(row[0]) for row in probe.execute('PRAGMA quick_check(1)').fetchall()]
        except sqlite3.DatabaseError as exc:
            if _is_transient_sqlite_error(exc):
                raise
            return None
        finally:
            probe.close()
        return identity if _integrity_messages_ok(messages) and _db_file_identity(path) == identity else None
    _messages, reason = _probe_for_corruption(resolved)
    if reason is None and _db_file_identity(path) == identity:
        cache.remember(resolved, identity, started)
        return identity
    return None


def connect(db_path: Optional[Path] = None, *, board: Optional[str] = None,
            check_same_thread: bool = True) -> sqlite3.Connection:
    """Open (and initialize if needed) the kanban DB. WAL is (re)enabled on
    every connection so a re-created file stays robust; the first connection
    per path auto-runs :func:`init_db`, later ones skip via
    ``_INITIALIZED_PATHS``. Path: explicit ``db_path``, else ``board``, else
    :func:`kanban_db_path` (``HERMES_KANBAN_DB`` -> ``HERMES_KANBAN_BOARD`` ->
    ``<root>/kanban/current`` -> ``default``)."""
    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)
    ensure_kanban_test_isolation(path)
    from agent.delegation_context import kanban_path_is_fenced
    if kanban_path_is_fenced(path):
        # Reads must not enter schema/backfill write transactions. Never create a
        # missing board or migrate on a descendant's behalf; the owner initializes it.
        if not path.exists():
            # Name the fence: a bare ``?mode=ro`` open of a missing file only says SQLite's
            # "unable to open database file", which reads like a lockguard/filesystem bug.
            from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
            marker = os.environ.get(DELEGATED_CHILD_ENV_MARKER, "") or "<in-process delegate>"
            raise PermissionError(
                f"kanban board {path} is fenced for this delegated/worker process "
                f"({DELEGATED_CHILD_ENV_MARKER}={marker}) and has no database; "
                "descendants cannot create boards"
            )
        conn = _kanban_lockguard.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.text_factory = _kb._lossy_text
        if not _schema_is_present(conn):
            conn.close()
            raise PermissionError("Kanban descendants require an initialized board; ask its owner to initialize it")
        return conn
    _refuse_dead_board_resurrection(path, board)
    _schema_owner.refuse_missing_board(path)  # a non-installed core never creates a home's board file [daveey]
    path.parent.mkdir(parents=True, exist_ok=True)

    # Fast path: once THIS process has initialized this path, skip the
    # cross-process init lock. Taking it on every connect let a single stalled
    # holder (e.g. an external `hermes kanban list` mid-integrity-probe) block
    # the gateway dispatcher's next-tick connect() forever, and steady-state has
    # nothing for it to protect (no schema/migration writes).
    resolved = str(path.resolve())
    if resolved in _schema_owner.READ_ONLY:  # a non-installed core found this board's schema not its own
        return _schema_owner.open_read_only(path, _schema_owner.READ_ONLY[resolved],
                                            timeout_s=_resolve_busy_timeout_ms() / 1000.0, text_factory=_kb._lossy_text)
    if resolved in _INITIALIZED_PATHS:
        conn, schema_present = _open_configured(path, _schema_is_present, check_same_thread=check_same_thread)
        if schema_present:
            return conn
        # Cache says "initialized", file says otherwise: it was deleted or
        # replaced under a live process and the open silently recreated an empty
        # DB. Left alone, every query fails with "no such table: tasks" for the
        # rest of the process's life. Drop the stale entry and re-init.
        conn.close()
        with _INIT_LOCK:
            # Drop the stale cache entry and fall through to the full init path, which re-runs the header
            # and integrity probes and the schema script under the cross-process lock. See #83445.
            _INITIALIZED_PATHS.discard(resolved)
        _kb._log.warning(
            "kanban DB %s lost its schema after this process initialized it "
            "(deleted or replaced externally); re-initializing.",
            path,
        )

    with _INIT_LOCK:
        cold_lock = _COLD_PATH_LOCKS.setdefault(resolved, threading.RLock())
    with cold_lock:
        # One probe per cold path in this process; unrelated processes can scan
        # concurrently. Do not hold _INIT_LOCK while waiting for another process.
        if resolved in _INITIALIZED_PATHS:
            return connect(path, check_same_thread=check_same_thread)
        return _connect_cold(path, check_same_thread=check_same_thread)


def _connect_cold(path: Path, *, check_same_thread: bool) -> sqlite3.Connection:
    # Imports/attestation and full scans must not convoy unrelated fresh CLIs
    # behind the exclusive schema turn. SQLite protects the probe's snapshot;
    # all application repair/quarantine and schema changes remain below the lock.
    from hermes_state import preflight_db_writability
    preflight_db_writability(path, db_label=f"kanban.db ({path.name})")
    _validate_sqlite_header(path)
    checked_identity = _healthy_preprobe_identity(path)
    with _cross_process_init_lock(path):
        preflight_db_writability(path, db_label=f"kanban.db ({path.name})")
        _validate_sqlite_header(path)
        if checked_identity is None or checked_identity != _db_file_identity(path):
            _guard_existing_db_is_healthy(path)
        resolved = str(path.resolve())

        def _init_if_needed(conn: sqlite3.Connection) -> Optional[str]:
            # Idempotent; runs under _INIT_LOCK so same-process dispatcher
            # threads can't race the ALTER TABLE pass with stale PRAGMA snapshots.
            if resolved not in _INITIALIZED_PATHS:
                # Only the home's installed core changes its board's schema (kanban_schema_owner). [daveey]
                refusal = _schema_owner.check(conn, path)
                if refusal:
                    return refusal
                if refusal == "":  # at par: no schema pass, but keep the board's sync mode (ids, Board leases);
                    # the display-only activity revision is skipped too (its readers fall back to stat keys)
                    _kb._sync.register_without_install(conn, resolved)
                    _INITIALIZED_PATHS.add(resolved)
                    return None
                apply_schema_steps(conn)
                _kb._sync.install_or_remove(conn, resolved)
                _ensure_activity_revision(conn, resolved)
                _INITIALIZED_PATHS.add(resolved)
            return None

        conn, refusal = _open_configured(path, _init_if_needed, check_same_thread=check_same_thread)
    if refusal:
        conn.close()
        return _schema_owner.open_read_only(path, refusal, timeout_s=_resolve_busy_timeout_ms() / 1000.0,
                                            text_factory=_kb._lossy_text)
    return conn


def apply_schema_steps(conn: sqlite3.Connection) -> None:
    """Every table/column step of connect()'s schema pass. kanban_schema_owner replays this same function on an
    in-memory DB to judge "at par", so a step added here is never missed there. [daveey]"""
    conn.executescript(_kb.SCHEMA_SQL)
    _migrate_add_optional_columns(conn)
    from hermes_cli.kanban_wake_episode import ensure_schema
    ensure_schema(conn)
    from hermes_cli import kanban_source_receipt
    kanban_source_receipt.ensure_schema(conn)  # before the capture triggers that read it


@contextlib.contextmanager
def connect_closing(db_path: Optional[Path] = None, *, board: Optional[str] = None):
    """Open a kanban DB connection and guarantee it is closed on exit. Use
    instead of ``with kb.connect() as conn:`` — sqlite3's context manager only
    commits/rolls back, it does NOT close the fd, so long-lived processes
    (gateway, dashboard) leak FDs until ``[Errno 24] Too many open files``.

    See #33159 for the production incident.
    """
    conn = connect(db_path=db_path, board=board)
    try:
        yield conn
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def init_db(db_path: Optional[Path] = None, *, board: Optional[str] = None) -> Path:
    """Create the schema if it doesn't exist; return the path used. Unlike
    :func:`connect`'s cached first-time auto-init, this always re-runs the
    migration pass — callers that know the on-disk schema may have drifted
    (tests writing legacy event kinds, external upgrades) use it to force it."""
    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)
    ensure_kanban_test_isolation(path)
    _refuse_dead_board_resurrection(path, board)
    _schema_owner.refuse_missing_board(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Clear the cache entry so connect() re-runs schema + migrations.
    with _INIT_LOCK:
        _INITIALIZED_PATHS.discard(str(path.resolve()))
    with contextlib.closing(connect(path)):
        pass
    return path


# Nullable/defaulted columns of the v1 ``tasks`` CREATE TABLE that external
# harnesses seeding a board with a reduced schema have omitted. Hermes's own
# DBs always carry them, so this is a no-op there; without it a board that
# also has ``task_runs`` fails every ``connect()`` inside
# ``_backfill_legacy_inflight_runs`` ("no such column: claim_lock") — before
# ``_INITIALIZED_PATHS`` caches, so the dispatcher re-raises each tick (#112953).
# DDL must match SCHEMA_SQL exactly.
_BASE_TASK_COLUMNS = (
    ("body", "body TEXT"),
    ("assignee", "assignee TEXT"),
    ("priority", "priority INTEGER DEFAULT 0"),
    ("created_by", "created_by TEXT"),
    ("started_at", "started_at INTEGER"),
    ("completed_at", "completed_at INTEGER"),
    ("workspace_kind", "workspace_kind TEXT NOT NULL DEFAULT 'scratch'"),
    ("workspace_path", "workspace_path TEXT"),
    ("claim_lock", "claim_lock TEXT"),
    ("claim_expires", "claim_expires INTEGER"),
)

# Additive ``tasks`` columns in the order legacy DBs receive them (= physical
# column order for ``SELECT *`` on migrated boards).
_EARLY_TASK_COLUMNS = (
    ("tenant", "tenant TEXT"),
    ("result", "result TEXT"),
    ("branch_name", "branch_name TEXT"),
    ("project_id", "project_id TEXT"),
    ("idempotency_key", "idempotency_key TEXT"),
)

# (new column, ddl, legacy source column, copy statement) — see the
# RENAME-avoidance note in ``_migrate_add_optional_columns``.
_RENAMED_TASK_COLUMNS = (
    (
        "consecutive_failures", "consecutive_failures INTEGER NOT NULL DEFAULT 0",
        "spawn_failures", "UPDATE tasks SET consecutive_failures = COALESCE(spawn_failures, 0)",
    ),
    ("worker_pid", "worker_pid INTEGER", None, None),
    (
        "last_failure_error", "last_failure_error TEXT",
        "last_spawn_error", "UPDATE tasks SET last_failure_error = last_spawn_error",
    ),
)

# NULL / 0 defaults below reproduce the behaviour existing rows had before the
# column existed.
_LATER_TASK_COLUMNS = (
    ("max_runtime_seconds", "max_runtime_seconds INTEGER"),
    ("last_heartbeat_at", "last_heartbeat_at INTEGER"),
    ("current_run_id", "current_run_id INTEGER"),
    ("workflow_template_id", "workflow_template_id TEXT"),
    ("current_step_key", "current_step_key TEXT"),
    # JSON array of skill names the dispatcher force-loads via --skills.
    ("skills", "skills TEXT"),
    ("requires", "requires TEXT"),
    # Per-task override for the consecutive-failure circuit breaker; NULL =
    # ``kanban.failure_limit`` config, then ``DEFAULT_FAILURE_LIMIT``.
    ("max_retries", "max_retries INTEGER"),
    ("model_override", "model_override TEXT"),
    ("provider_override", "provider_override TEXT"),
    ("model_pin_mandatory", "model_pin_mandatory INTEGER"),  # 1 = a quota wall never moves the pin
    ("reasoning_effort", "reasoning_effort TEXT"),
    # Ralph-style goal loop toggle; 0 = classic single-shot worker.
    ("goal_mode", "goal_mode INTEGER NOT NULL DEFAULT 0"),
    ("review_required", "review_required INTEGER NOT NULL DEFAULT 0"),
    ("goal_max_turns", "goal_max_turns INTEGER"),
    ("completion_contract", "completion_contract TEXT"),
    ("placement_policy", "placement_policy TEXT"),
    ("admission_class", "admission_class TEXT NOT NULL DEFAULT 'normal'"),
    ("admission_frees", "admission_frees TEXT"),
    # Local-only: a picked-up foreign card's origin, read from the replica at pickup (its chat links stay out).
    ("admission_origin", "admission_origin TEXT"),
    ("session_id", "session_id TEXT"),
    # Typed operational reason; neither NULL nor capability implies a human ask.
    ("block_kind", "block_kind TEXT"),
    ("human_request", "human_request TEXT"),
    ("containment_episode", "containment_episode TEXT"),
    ("block_recurrences", "block_recurrences INTEGER NOT NULL DEFAULT 0"),
    # Spawn-time start fingerprint of worker_pid (PID-reuse guard; NULL = legacy row).
    ("worker_started_at", "worker_started_at INTEGER"),
)

_NOTIFY_SUB_COLUMNS = (
    ("last_ping_event_id", "last_ping_event_id INTEGER NOT NULL DEFAULT 0"),
    ("notifier_profile", "notifier_profile TEXT"),
    ("delivery_mode", "delivery_mode TEXT NOT NULL DEFAULT 'notify'"),
    ("chat_type", "chat_type TEXT"),
    # Platform-specific stable alt ID (Signal UUID, Feishu union_id, ...)
    # so an active-wake replay reconstructs the SAME ``build_session_key``
    # (which prefers ``user_id_alt``). NULL is inert.
    ("user_id_alt", "user_id_alt TEXT"),
    ("delivery_metadata", "delivery_metadata TEXT"),
    # In-flight notice claim (tui consumers): first unacknowledged cursor + holder process. NULL = none. [daveey]
    ("inflight_from", "inflight_from INTEGER"),
    ("inflight_pid", "inflight_pid INTEGER"),
    ("inflight_start", "inflight_start INTEGER"),
    # Epoch seconds of the earliest outstanding claim: a LIVE holder's claim older than NOTIFY_CLAIM_STALE_S no
    # longer blocks other consumers (t_01a199de3003e911). NULL = none, or written before this column. [daveey]
    ("inflight_at", "inflight_at INTEGER"),
    # The card's last event when the row was inserted (its starting cursor; trg_notify_sub_created_event): a row
    # never delivers an event written before it existed. NULL = inserted before this column. [daveey]
    ("created_event_id", "created_event_id INTEGER"),
)

_TASK_RUN_COLUMNS = (
    ("admission_pool", "admission_pool TEXT"),
    ("admission_origin", "admission_origin TEXT"),
    ("admission_class", "admission_class TEXT"),
    # Spawn-time start fingerprint of the run's worker_pid (PID-reuse guard for the
    # terminal-worker reaper; NULL = legacy row, never signalled).
    ("worker_started_at", "worker_started_at INTEGER"),
)


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        f"SELECT name FROM sqlite_master WHERE type='table' AND name='{table}'"
    ).fetchone() is not None


def _migrate_add_optional_columns(conn: sqlite3.Connection) -> None:
    """Add columns introduced after v1 to legacy DBs (called via ``init_db``)."""
    if _table_exists(conn, "task_wake_checks"):
        _add_column_if_missing(conn, "task_wake_checks", "generation", "generation TEXT")
        _add_column_if_missing(conn, "task_wake_checks", "purpose", "purpose TEXT NOT NULL DEFAULT 'wake'")
        _add_column_if_missing(conn, "task_wake_checks", "first_failure_at", "first_failure_at INTEGER")
        _add_column_if_missing(conn, "task_wake_checks", "confirm_fails", "confirm_fails INTEGER NOT NULL DEFAULT 0")
    cols = _column_names(conn, "tasks")
    for name, ddl in _BASE_TASK_COLUMNS + _EARLY_TASK_COLUMNS:
        if name not in cols:
            _add_column_if_missing(conn, "tasks", name, ddl)

    # Re-snapshot: DBs partially migrated by older releases may already carry
    # later columns (e.g. ``consecutive_failures``), keeping the legacy-column
    # migration idempotent.
    cols = _column_names(conn, "tasks")

    # Legacy renames via ADD-then-copy rather than ``RENAME COLUMN``: very old
    # DBs may lack the legacy column entirely (RENAME raises "no such column"),
    # and RENAME reparses the whole schema, failing if views/triggers reference
    # the old name. Historical counter values are preserved when present.
    for name, ddl, legacy, copy_sql in _RENAMED_TASK_COLUMNS:
        if name not in cols:
            added = _add_column_if_missing(conn, "tasks", name, ddl)
            if added and legacy is not None and legacy in cols:
                conn.execute(copy_sql)
    for name, ddl in _LATER_TASK_COLUMNS:
        if name not in cols:
            _add_column_if_missing(conn, "tasks", name, ddl)

    # Indexes over additive ``tasks`` columns must be created AFTER the columns
    # exist: ``executescript`` parses each statement against the live schema,
    # so a ``CREATE INDEX`` over a missing column in SCHEMA_SQL would abort
    # init on legacy boards before the ALTER TABLE pass runs. ``IF NOT EXISTS``
    # keeps re-running here cheap and correct on fresh DBs.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_assignee_status ON tasks(assignee, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_idempotency ON tasks(idempotency_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_session_id ON tasks(session_id)")
    # [daveey] G2: partial indexes over the rows the every-tick, process-liveness reclaim sweeps start from
    # (``release_leftover_local_claims``, ``reap_terminal_workers``, ``rate_limit_storm``). Liveness can't be
    # gated on a revision, so the empty case must be cheap: an index holding only the candidates (almost always
    # none), instead of a scan of every task or run per tick. Each sweep's WHERE repeats the index's WHERE.
    # The task_runs ones (``_RUN_PARTIAL_INDEXES``) are made with that table's columns below.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_claim_lock ON tasks(status) WHERE claim_lock IS NOT NULL")

    # [daveey] task_comments.origin_gateway: which gateway a comment came from (relay sender), so wake
    # probes match the gateway, not a free-text author. Back-filled from ``hub:gw:<x>`` / ``<x>/t_...``.
    from hermes_cli.kanban_comment_origin import ensure_origin_column
    ensure_origin_column(conn)
    _add_column_if_missing(conn, "task_events", "origin_gateway", "origin_gateway TEXT")

    # task_events.run_id back-fills as NULL for historical events (they predate
    # runs and can't be attributed).
    if "run_id" not in _column_names(conn, "task_events"):
        _add_column_if_missing(conn, "task_events", "run_id", "run_id INTEGER")

    # Same ordering rule as the ``tasks`` indexes above: index after column.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_run ON task_events(run_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_kind_task_id ON task_events(kind, task_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_task_id ON task_events(task_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_causal_id ON task_events(task_id, id) WHERE kind!='dispatch_skipped'")
    conn.execute(_EVENT_PARK_HISTORY_INDEX.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))
    conn.execute(_EVENT_WAIT_END_INDEX.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))
    conn.execute(_EVENT_BLOCKER_ASSERT_INDEX.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))

    if _table_exists(conn, "kanban_notify_subs"):
        notify_cols = _column_names(conn, "kanban_notify_subs")
        for name, ddl in _NOTIFY_SUB_COLUMNS:
            if name in notify_cols:
                continue
            _add_column_if_missing(conn, "kanban_notify_subs", name, ddl)
            if name == "delivery_mode":
                # Backfill ONLY on first-add: pre-column gateway subscriptions
                # had de facto active wake; defaulting them to 'notify' would
                # silently disable that on upgrade. TUI/CLI rows keep 'notify'
                # (matches _maybe_auto_subscribe). A later explicit downgrade
                # is never overwritten.
                conn.execute(
                    "UPDATE kanban_notify_subs SET delivery_mode = 'notify+wake' "
                    "WHERE platform != 'tui'"
                )

    if _table_exists(conn, "task_runs"):
        run_cols = _column_names(conn, "task_runs")
        for name, ddl in _TASK_RUN_COLUMNS:
            if name not in run_cols:
                _add_column_if_missing(conn, "task_runs", name, ddl)
        _ensure_run_partial_indexes(conn)
        _ensure_run_started_index(conn)
        _backfill_legacy_inflight_runs(conn)

    # One-shot event-kind rename: old names still worked but were awkward on
    # the wire. Fires once per DB — after the UPDATE no rows match.
    for old, new in (
        ("ready", "promoted"),
        ("priority", "reprioritized"),
        ("spawn_auto_blocked", "gave_up"),
    ):
        conn.execute("UPDATE task_events SET kind = ? WHERE kind = ?", (new, old))

    if (_table_exists(conn, "kanban_notify_subs") and "delivery_metadata" in _column_names(conn, "kanban_notify_subs")
            and "created_at" in _column_names(conn, "tasks")):
        # Unstamped legacy 'hub' subs get origin/shepherd provenance so inheritance can tell them apart. A legacy
        # tasks table without created_at can't date its rows: leave them unstamped (inherit-time fallback). [daveey]
        from hermes_cli.kanban_db_notify import stamp_legacy_hub_sub_provenance
        try:
            stamp_legacy_hub_sub_provenance(conn)
        except PermissionError:
            pass  # a read-only (delegated-child) opener: the next writer stamps; inheritance has a fallback

    from hermes_cli.kanban_origin_intent_carry import ensure_task_index
    ensure_task_index(conn)
    _rebuild_drifted_tables(conn)
    ensure_run_bookkeeping_index(conn)
    _ensure_notify_sub_triggers(conn)


# [daveey] Covering index for the board GET's exact run-bookkeeping overlay
# (``plugins/kanban/dashboard/board_run_history._signatures``): every refresh after a commit re-reads these
# columns for every run of every displayed card, because P2 does not mark bookkeeping-only writes. Without
# it each of those ~2k runs is a seek into a wide (summary/metadata) table row: 3.7 ms of SQL on the hub
# board versus 1.3 ms from this index. Its columns are ``kanban_activity_revision.BOOKKEEPING_COLUMNS
# ['task_runs']`` that exist in the file; ``sync_version`` appears once sync installs it, which re-runs this.
RUN_BOOKKEEPING_INDEX = "idx_runs_task_bookkeeping"
_RUN_BOOKKEEPING_ORDER = ("claim_lock", "claim_expires", "last_heartbeat_at", "worker_pid", "worker_started_at",
                          "sync_version")


def ensure_run_bookkeeping_index(conn: sqlite3.Connection) -> None:
    """Create (or re-create for a new column set) :data:`RUN_BOOKKEEPING_INDEX`. No write when it is current."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(task_runs)")}
    if not {"id", "task_id"} <= cols:
        return
    want = [c for c in _RUN_BOOKKEEPING_ORDER if c in cols]
    ddl = f"CREATE INDEX {RUN_BOOKKEEPING_INDEX} ON task_runs(task_id, id{''.join(', ' + c for c in want)})"
    found = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
                         (RUN_BOOKKEEPING_INDEX,)).fetchone()
    if found is not None and found[0] == ddl:
        return
    if found is not None:
        conn.execute(f"DROP INDEX {RUN_BOOKKEEPING_INDEX}")
    conn.execute(ddl)


def _ensure_notify_sub_triggers(conn: sqlite3.Connection) -> None:
    """Stamp ``created_event_id`` on every new notify row (after any rebuild, which drops a table's triggers): the
    sibling-leg rules read it to tell an event written before the row existed from one it delivered. [daveey]"""
    if _table_exists(conn, "kanban_notify_subs"):
        conn.execute("CREATE TRIGGER IF NOT EXISTS trg_notify_sub_created_event AFTER INSERT ON kanban_notify_subs "
                     "WHEN NEW.created_event_id IS NULL BEGIN UPDATE kanban_notify_subs SET created_event_id = "
                     "NEW.last_event_id WHERE rowid = NEW.rowid; END")


def _backfill_legacy_inflight_runs(conn: sqlite3.Connection) -> None:
    """One-shot backfill: tasks 'running' before runs existed carried
    claim_lock / claim_expires / worker_pid on the task row; synthesize a
    matching task_runs row so end-run / heartbeat have something to write.
    write_txn serializes against concurrent dispatchers, and the per-row
    UPDATE uses ``current_run_id IS NULL`` as a CAS guard so a racing claim
    can't produce an orphaned row."""
    # A replica can receive a running task before its run page. That is not
    # legacy executor state: synthesizing a run here captures a phantom local
    # current_run_uid which then masks every authoritative feed echo.
    from pathlib import Path
    from hermes_cli.kanban_db_sync import SHADOW_DIR
    path = _main_db_file(conn)
    if path and Path(path).parent.name == SHADOW_DIR:
        return
    # Primary files also receive paged canonical tasks. A versioned task is
    # not evidence of pre-ledger local execution, even outside sync-shadow.
    # Preserve unversioned legacy backfill and never rewrite existing custody.
    unversioned = " AND sync_version IS NULL" if "sync_version" in _column_names(conn, "tasks") else ""
    with write_txn(conn):
        inflight = conn.execute(
            "SELECT id, assignee, claim_lock, claim_expires, worker_pid, "
            "       max_runtime_seconds, last_heartbeat_at, started_at "
            "FROM tasks "
            "WHERE status = 'running' AND current_run_id IS NULL" + unversioned
        ).fetchall()
        for row in inflight:
            started = row["started_at"] or int(time.time())
            cur = conn.execute(
                """
                INSERT INTO task_runs (
                    task_id, profile, status,
                    claim_lock, claim_expires, worker_pid,
                    max_runtime_seconds, last_heartbeat_at,
                    started_at
                ) VALUES (?, ?, 'running', ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["id"], row["assignee"], row["claim_lock"],
                    row["claim_expires"], row["worker_pid"],
                    row["max_runtime_seconds"], row["last_heartbeat_at"],
                    started,
                ),
            )
            # CAS: only install the pointer if nothing claimed the task
            # since our SELECT (belt-and-suspenders under write_txn). On
            # failure mark the orphan run row reclaimed so it doesn't
            # look in-flight.
            upd = conn.execute(
                "UPDATE tasks SET current_run_id = ? "
                "WHERE id = ? AND current_run_id IS NULL",
                (cur.lastrowid, row["id"]),
            )
            if upd.rowcount != 1:
                conn.execute(
                    "UPDATE task_runs SET status = 'reclaimed', "
                    "    outcome = 'reclaimed', ended_at = ? "
                    "WHERE id = ?",
                    (int(time.time()), cur.lastrowid),
                )


# Legacy DBs used a ``TEXT PRIMARY KEY`` id (nullable ``TEXT last_event_id``
# for ``kanban_notify_subs``); the additive migrations can't change a column
# type, so drift requires a rebuild. Each entry pairs the canonical CREATE
# TABLE with the indexes DROP TABLE takes down with it.
# ``test_rebuilt_schema_matches_fresh`` guards this against SCHEMA_SQL drift.
# The current schema uses ``INTEGER PRIMARY KEY AUTOINCREMENT`` / ``INTEGER NOT NULL DEFAULT 0``. ``CREATE
# TABLE IF NOT EXISTS`` skips existing tables regardless of schema and ``_add_column_if_missing`` only adds
# columns, so neither can fix a drifted column type — the table must be rebuilt. See #35096. Each entry
# pairs the canonical CREATE TABLE with the CREATE INDEX statements that DROP TABLE would otherwise take
# down with it (including ``idx_events_run``, added by the additive pass above). To guard against this list
# drifting from SCHEMA_SQL, ``test_rebuilt_schema_matches_fresh`` asserts a rebuilt legacy DB is
# byte-identical to a fresh one.
# [daveey] G2: partial indexes over task_runs for the every-tick reclaim sweeps (see ``idx_tasks_claim_lock``):
# ``reap_terminal_workers`` (worker_pid) and the rate-limit storm. ``idx_runs_blocker_assert`` serves the
# shared-blocker lanes' assertion scan (``blocker_states``), which reread every run's metadata on each pass the
# board revision forces (~21 ms on the hub board); only ~100 runs carry a blocker id.
_RUN_PARTIAL_INDEXES = (
    "CREATE INDEX idx_runs_worker_pid ON task_runs(ended_at) WHERE worker_pid IS NOT NULL",
    "CREATE INDEX idx_runs_rate_limited ON task_runs(ended_at) WHERE outcome = 'rate_limited'",
    "CREATE INDEX idx_runs_blocker_assert ON task_runs(ended_at) WHERE metadata LIKE '%\"blocker_id\"%'",
)
# [daveey] The same for task_events: ``kanban_shared_blockers._unblocked_since_assertion`` asks, per ready card
# behind a blocker per tick, for the board's assertions at or after the card's unblock second. Without this
# index that read walked every blocked/scheduled event (~19k of ~886k on the hub board, ~18-60 ms per call);
# ~1k of them carry a blocker id. Its WHERE is repeated verbatim by that query, which names it (INDEXED BY).
_EVENT_BLOCKER_ASSERT_INDEX = (
    "CREATE INDEX idx_events_blocker_assert ON task_events(created_at) WHERE kind IN "
    "('blocked', 'scheduled', 'continued', 'block_loop_detected') AND payload LIKE '%\"blocker_id\"%'"
)


_RUN_STARTED_INDEX = (
    "CREATE INDEX idx_runs_started_at ON task_runs(started_at) "
    "WHERE (started_at+0 IS NULL OR started_at+0 IS NOT NULL)"
)


def _ensure_run_started_index(conn: sqlite3.Connection) -> None:
    # The tautology admits every storage class, but only the starvation query
    # spells it: other run readers must not acquire a new implicit scan order.
    # Legacy TEXT-PK tables may lack this column until the rebuild below.
    if "started_at" in _column_names(conn, "task_runs"):
        existing = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_runs_started_at'"
        ).fetchone()
        if existing is not None and existing[0] == _RUN_STARTED_INDEX:
            return
        if existing is not None:
            conn.execute("DROP INDEX idx_runs_started_at")
        conn.execute(_RUN_STARTED_INDEX)


def _ensure_run_partial_indexes(conn: sqlite3.Connection) -> None:
    # A legacy TEXT-PK task_runs can lack base columns (``ended_at``) that the additive pass never adds; the
    # rebuild (``_REBUILD_SPECS``) recreates the table with these indexes, so skip them here until then.
    if not {"ended_at", "worker_pid", "outcome", "metadata"} <= _column_names(conn, "task_runs"):
        return
    for ddl in _RUN_PARTIAL_INDEXES:
        conn.execute(ddl.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))


_EVENT_PARK_HISTORY_INDEX = (
    "CREATE INDEX idx_events_park_history ON task_events(id) "
    "WHERE kind IN ('scheduled','continued') AND typeof(kind)='text'"
)


_EVENT_WAIT_END_INDEX = (
    "CREATE INDEX idx_events_wait_end ON task_events(task_id,id) WHERE kind IN "
    "('condition_met','continuation_woken','promoted','promoted_manual','unblocked',"
    "'claimed','completed','archived') AND typeof(kind)='text'"
)


_REBUILD_SPECS = {
    "task_events": (
        "CREATE TABLE task_events ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " task_id TEXT NOT NULL, run_id INTEGER, kind TEXT NOT NULL,"
        " payload TEXT, created_at INTEGER NOT NULL)",
        (
            "CREATE INDEX idx_events_task ON task_events(task_id, created_at)",
            "CREATE INDEX idx_events_run ON task_events(run_id, id)",
            "CREATE INDEX idx_events_kind_task_id ON task_events(kind, task_id, id)",
            _EVENT_PARK_HISTORY_INDEX,
            _EVENT_WAIT_END_INDEX,
            _EVENT_BLOCKER_ASSERT_INDEX,
        ),
    ),
    "task_comments": (
        "CREATE TABLE task_comments ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " task_id TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL,"
        " created_at INTEGER NOT NULL)",
        ("CREATE INDEX idx_comments_task ON task_comments(task_id, created_at)",),
    ),
    "task_runs": (
        "CREATE TABLE task_runs ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " task_id TEXT NOT NULL, profile TEXT, step_key TEXT,"
        " status TEXT NOT NULL, claim_lock TEXT, claim_expires INTEGER,"
        " worker_pid INTEGER, worker_started_at INTEGER, max_runtime_seconds INTEGER,"
        " last_heartbeat_at INTEGER, started_at INTEGER NOT NULL,"
        " ended_at INTEGER, outcome TEXT, summary TEXT, metadata TEXT,"
        " error TEXT)",
        (
            "CREATE INDEX idx_runs_task ON task_runs(task_id, started_at)",
            "CREATE INDEX idx_runs_status ON task_runs(status)",
            _RUN_STARTED_INDEX,
            *_RUN_PARTIAL_INDEXES,
        ),
    ),
    "kanban_notify_subs": (
        "CREATE TABLE kanban_notify_subs ("
        " task_id TEXT NOT NULL, platform TEXT NOT NULL, chat_id TEXT NOT NULL,"
        " thread_id TEXT NOT NULL DEFAULT '', user_id TEXT, user_id_alt TEXT,"
        " chat_type TEXT,"
        " notifier_profile TEXT, delivery_mode TEXT NOT NULL DEFAULT 'notify',"
        " delivery_metadata TEXT, created_at INTEGER NOT NULL,"
        " last_event_id INTEGER NOT NULL DEFAULT 0,"
        " last_ping_event_id INTEGER NOT NULL DEFAULT 0,"
        " inflight_from INTEGER, inflight_pid INTEGER, inflight_start INTEGER, inflight_at INTEGER,"
        " created_event_id INTEGER,"
        " PRIMARY KEY (task_id, platform, chat_id, thread_id))",
        ("CREATE INDEX idx_notify_task ON kanban_notify_subs(task_id)",),
    ),
}


def _table_has_drifted(conn: sqlite3.Connection, table: str) -> bool:
    """True when ``table`` still carries the legacy (pre-AUTOINCREMENT) shape."""
    info = conn.execute(f"PRAGMA table_info({table})").fetchall()
    if not info:
        return False  # table absent — nothing to rebuild
    if table == "kanban_notify_subs":
        lei = next((c for c in info if c["name"] == "last_event_id"), None)
        return lei is not None and (lei["type"] or "").upper() != "INTEGER"
    # task_events / task_comments / task_runs: id must be INTEGER and a PK.
    id_col = next((c for c in info if c["name"] == "id"), None)
    if id_col is None:
        return False
    return not ((id_col["type"] or "").upper() == "INTEGER" and id_col["pk"])


def _rebuild_drifted_tables(conn: sqlite3.Connection) -> None:
    """Rebuild any kanban table whose column types drifted from SCHEMA_SQL.

    Drifted boards crash the gateway notifier (``int(None)`` on a NULL id) and
    never match ``id > cursor``, silently losing every notification. Legacy
    TEXT ids are dropped (AUTOINCREMENT reassigns) and cursors reset to 0, so
    the first post-migration tick replays history once — safe for a feature
    that was already fully broken. One transaction under ``connect()``'s init
    locks so an interruption can't leave a table half-renamed. Idempotent.

    Each affected table is rebuilt with the standard SQLite pattern — CREATE new → INSERT shared columns →
    DROP old → RENAME — recreating its indexes too (DROP TABLE takes them down). See #35096.
    """
    drifted = [t for t in _REBUILD_SPECS if _table_has_drifted(conn, t)]
    if not drifted:
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in drifted:
            create_sql, index_sqls = _REBUILD_SPECS[table]
            old_cols = [c["name"] for c in conn.execute(f"PRAGMA table_info({table})")]
            _kb._log.info("kanban migration: rebuilding %s to match current schema", table)
            conn.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
            conn.execute(create_sql)
            new_cols = _column_names(conn, table)
            if table == "kanban_notify_subs":
                # Cast the legacy TEXT cursor to INTEGER; NULL / non-numeric → 0.
                drop, extra_cols = "last_event_id", ", last_event_id"
                extra_select = ", COALESCE(CAST(last_event_id AS INTEGER), 0)"
            else:
                # Drop the legacy TEXT id; AUTOINCREMENT reassigns it.
                drop, extra_cols, extra_select = "id", "", ""
            cols_csv = ", ".join(c for c in old_cols if c in new_cols and c != drop)
            conn.execute(
                f"INSERT INTO {table} ({cols_csv}{extra_cols}) "
                f"SELECT {cols_csv}{extra_select} FROM {table}_legacy"
            )
            conn.execute(f"DROP TABLE {table}_legacy")
            for index_sql in index_sqls:
                conn.execute(index_sql)
        conn.execute("COMMIT")
    except Exception:
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("ROLLBACK")
        raise


def _check_file_length_invariant(conn: sqlite3.Connection) -> None:
    """Raise ``sqlite3.DatabaseError`` if the file is shorter than its header
    page count claims (torn-extend). Both sides are read WITHOUT opening the
    database file (``PRAGMA page_count`` on the existing connection; ``stat()``
    for disk): an earlier bare ``open(path,"rb")`` probe was wrong because
    ``close()`` cancels every POSIX advisory lock this process holds on the
    file, silently dropping concurrent writers' (and a running VACUUM's) locks
    and letting other processes write into a database a writer still believed
    it owned (sqlite.org/howtocorrupt.html §2.2)."""
    from hermes_cli.sqlite_safe_read import file_length_matches_header

    # In WAL mode a just-committed page can still live in -wal, so the main
    # file legitimately lags its page count; only enforce under a rollback
    # journal, where every committed page must already be in the main file.
    try:
        row = conn.execute("PRAGMA journal_mode").fetchone()
        journal_mode = str(row[0]).lower() if row and row[0] is not None else ""
    except sqlite3.Error:
        return
    if journal_mode == "wal":
        return

    if file_length_matches_header(conn) is False:
        raise sqlite3.DatabaseError(
            "torn-extend detected: the database file is shorter than its "
            "header page count claims"
        )


# SQLite's busy_timeout backoff is near-deterministic, so stampeding writers
# re-collide in lockstep; a jittered 20-150ms retry on the transaction boundary
# breaks the convoy (mirrors state.db). Only BEGIN IMMEDIATE and COMMIT are
# retried — idempotent re-issues, so a CAS inside write_txn is never replayed.
# 5 retries (not state.db's 15): the 120s busy_timeout absorbs most waits.
_BUSY_MAX_RETRIES = 5
_BUSY_RETRY_MIN_S = 0.020  # 20ms
_BUSY_RETRY_MAX_S = 0.150  # 150ms


def _is_busy_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and (
        "database is locked" in str(exc).lower()
        or "database is busy" in str(exc).lower()
    )


def _execute_boundary_with_retry(conn: sqlite3.Connection, sql: str) -> None:
    from hermes_cli.kanban_dispatch_storage import execute_boundary
    if execute_boundary(conn, sql):
        return
    for attempt in range(_BUSY_MAX_RETRIES + 1):
        try:
            conn.execute(sql)
            return
        except sqlite3.OperationalError as exc:
            if not _is_busy_error(exc) or attempt == _BUSY_MAX_RETRIES:
                raise
            time.sleep(random.uniform(_BUSY_RETRY_MIN_S, _BUSY_RETRY_MAX_S))


def _main_db_file(conn: sqlite3.Connection) -> Optional[str]:
    """Filesystem path of *conn*'s main database (None for in-memory / unreadable)."""
    try:
        for _seq, name, file in conn.execute("PRAGMA database_list") or ():
            if name == "main":
                return file or None
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return None


class _TxnBoundary:
    """Opt-in ``write_txn`` boundary: zero busy timeout while open, then restore
    it and run the idempotent release callback exactly once, before any
    post-commit hook. Inert when neither ``no_retry`` nor a callback is given."""

    def __init__(self, conn, no_retry, done):
        self.conn, self.no_retry, self.done = conn, no_retry, done
        self.prior_timeout: Optional[int] = None
        self.finished = False
        self.closed = False
        self.error: Optional[BaseException] = None

    def arm(self) -> None:
        if self.no_retry:
            self.prior_timeout = int(self.conn.execute("PRAGMA busy_timeout").fetchone()[0])
            self.conn.execute("PRAGMA busy_timeout=0")

    def execute(self, sql: str) -> None:
        if self.no_retry:
            self.conn.execute(sql)  # single attempt: no Python BEGIN/COMMIT retry
        else:
            _execute_boundary_with_retry(self.conn, sql)

    def rollback(self) -> None:
        """End SQLite ownership before releasing an opt-in external barrier."""
        if not (self.no_retry or self.done is not None):
            with contextlib.suppress(sqlite3.OperationalError):
                self.conn.execute("ROLLBACK")
            return
        try:
            self.conn.execute("ROLLBACK")
        except BaseException:
            logging.getLogger(__name__).exception("write_txn: rollback failed")
            try:
                live = bool(self.conn.in_transaction)
            except BaseException:
                logging.getLogger(__name__).exception(
                    "write_txn: in_transaction unreadable after failed rollback; treating the writer as live"
                )
                live = True  # unknown is treated as a live writer
            if not live:
                # SQLite already ended the transaction itself (disk full, I/O error): "no
                # transaction is active" leaves no writer, so the caller's connection stays open.
                return
            # A failed rollback can leave the writer live. Closing is the only
            # safe fallback before boundary_done; never shadow the original error.
            self.finished = True  # withhold callback if close itself fails
            try:
                self.conn.close()
            except BaseException:
                logging.getLogger(__name__).exception(
                    "write_txn: rollback and close failed; withholding boundary_done"
                )
            else:
                self.closed = True
                self.prior_timeout = None  # closed connections cannot restore it
                self.finished = False

    def cleanup_failed(self) -> None:
        """Preserve the propagating error, even if rollback or finish is interrupted."""
        try:
            self.rollback()
        except BaseException:
            if not (self.no_retry or self.done is not None):
                raise  # keep default-path behavior
            logging.getLogger(__name__).exception("write_txn: cleanup interrupted")
        try:
            self.finish()
        except BaseException:
            if not (self.no_retry or self.done is not None):
                raise  # keep default-path behavior
            logging.getLogger(__name__).exception("write_txn: cleanup finish interrupted")

    def finish(self) -> None:
        if self.finished:
            return
        if (self.no_retry or self.done is not None) and not self.closed:
            try:
                live = bool(self.conn.in_transaction)
            except BaseException:
                logging.getLogger(__name__).exception(
                    "write_txn: in_transaction unreadable before boundary_done; treating the writer as live"
                )
                live = True
            if live:
                try:
                    self.conn.execute("ROLLBACK")
                except BaseException:
                    logging.getLogger(__name__).exception("write_txn: final rollback failed")
                try:
                    self.conn.close()
                except BaseException:
                    logging.getLogger(__name__).exception(
                        "write_txn: final close failed; withholding boundary_done"
                    )
                    self.finished = True
                    return
                self.closed = True
                self.prior_timeout = None
        self.finished = True
        try:
            if self.prior_timeout is not None:
                self.conn.execute(f"PRAGMA busy_timeout={self.prior_timeout}")
        except BaseException as exc:  # still run the release callback
            logging.getLogger(__name__).exception(
                "write_txn: restoring busy_timeout failed; still invoking boundary_done"
            )
            self.error = exc
        if self.done is not None:
            try:
                self.done()
            except BaseException as exc:
                logging.getLogger(__name__).exception("write_txn: boundary_done failed")
                self.error = self.error or exc

    def raise_pending(self) -> None:
        if self.error is not None:
            raise self.error


@contextlib.contextmanager
def write_txn(
    conn: sqlite3.Connection,
    *,
    allow_nested: bool = False,
    no_retry: bool = False,
    boundary_done=None,
):
    """IMMEDIATE write transaction; a claim CAS inside is atomic — at most one
    concurrent writer succeeds.

    Nesting is an explicit opt-in (``allow_nested=True`` → savepoint; otherwise
    a loud ``RuntimeError``). Only composition primitives (``create_task``,
    ``add_comment``) opt in — helpers with post-commit side effects
    (``complete_task`` & co.) must never run under an open outer transaction,
    since those side effects would fire while the outer txn can still roll back.

    ``no_retry=True`` is a one-attempt mode: SQLite busy_timeout is 0 and BEGIN /
    COMMIT are not retried; it rejects nesting. ``boundary_done`` is an
    idempotent release callback invoked once after COMMIT / rollback / BEGIN
    failure (after the busy timeout is restored) and BEFORE every annotation,
    run-end-lease and wake hook. Callers should also release in their own
    ``finally``. A callback or timeout-restore failure after COMMIT skips those
    hooks (committed bytes remain) and is raised; queued leases are discarded
    locally and fall back to server expiry. Cleanup errors, including rollback,
    close and callback BaseException, deliberately never shadow a body/BEGIN/COMMIT
    error. Opt-in mode confirms ownership ended before the callback; an interrupted
    or unreadable boundary gets one final rollback attempt and close. If close
    fails, the callback is withheld. The default path is unchanged.
    In opt-in mode an interrupt in the cleanup finish or the safety net is logged
    and never replaces the propagating error; a finish that never ran withholds the callback.
    """
    if (no_retry or boundary_done is not None) and getattr(conn, "in_transaction", False):
        raise RuntimeError(
            "write_txn: no_retry/boundary_done cannot be used inside an "
            "open transaction (no nested no_retry mode)"
        )
    boundary = _TxnBoundary(conn, no_retry, boundary_done)
    try:
        with _write_txn_body(conn, allow_nested, boundary) as c:
            yield c
    except BaseException:
        # Safety net (BaseException / pre-BEGIN failure); idempotent. In opt-in mode an
        # interrupt here is logged and never replaces the propagating error.
        try:
            boundary.finish()
        except BaseException:
            if not (no_retry or boundary_done is not None):
                raise  # keep default-path behavior
            logging.getLogger(__name__).exception("write_txn: safety-net finish interrupted")
        raise
    else:
        boundary.finish()  # idempotent


@contextlib.contextmanager
def _write_txn_body(conn, allow_nested, boundary):
    _kb._assert_not_delegated_child_mutation(_main_db_file(conn))
    if getattr(conn, "in_transaction", False):
        if not allow_nested:
            raise RuntimeError(
                "write_txn: already inside a transaction. Nested composition "
                "must opt in explicitly with write_txn(conn, allow_nested=True) "
                "(savepoint semantics; the inner RELEASE is not durable until "
                "the outer transaction commits)."
            )
        savepoint = f"hermes_nested_{secrets.token_hex(8)}"
        conn.execute(f"SAVEPOINT {savepoint}")
        try:
            yield conn
        except Exception:
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute(f"ROLLBACK TO {savepoint}")
                conn.execute(f"RELEASE {savepoint}")
            raise
        else:
            conn.execute(f"RELEASE {savepoint}")
        return

    from hermes_cli import kanban_annotation_mutation as annotation_mutation
    from hermes_cli import kanban_sync_status_origin as status_origin
    from hermes_cli import kanban_home_schema as home_schema

    # [daveey] Dispatch cancellation is a BaseException: a contended COMMIT must still roll back.
    from hermes_cli.kanban_dispatch_storage import DispatchWriteContended as _DispatchWriteContended
    boundary.arm()
    boundary.execute("BEGIN IMMEDIATE")
    opt_in = bool(boundary.no_retry or boundary.done is not None)
    try:
        with home_schema.first_install_scope(conn) as home_schema_first:
            home_schema_before = home_schema.begin(conn)
            annotation_scope = annotation_mutation.arm(conn)
            _local_status_wake.arm(conn)  # [daveey] record this txn's status changes for the awaited-card wake
            origin_armed = status_origin.arm(conn)
            yield conn
    except Exception:
        # SQLite may already have auto-rolled-back (EIO, contention, corruption);
        # don't let this secondary failure shadow the real one.
        boundary.cleanup_failed()
        _run_end_lease.flush(conn, committed=False)  # local discard only, no I/O
        raise
    except BaseException:
        if opt_in:
            boundary.cleanup_failed()
            _run_end_lease.flush(conn, committed=False)
        raise
    else:
        try:
            status_origin.bind(conn, origin_armed)
            home_schema_after = home_schema.finish(conn, home_schema_before, home_schema_first)
            boundary.execute("COMMIT")
        except (Exception, _DispatchWriteContended):
            # COMMIT exhausted retries with the txn still open; roll back so the
            # connection isn't poisoned for the next BEGIN IMMEDIATE.
            boundary.cleanup_failed()
            _run_end_lease.flush(conn, committed=False)
            raise
        except BaseException:
            if opt_in:
                boundary.cleanup_failed()
                _run_end_lease.flush(conn, committed=False)
            raise
        boundary.finish()
        if boundary.error is not None:
            # No network release after failed cleanup. Drop the id(conn)-keyed
            # queue locally; the Board lease falls back to server expiry.
            _run_end_lease.flush(conn, committed=False)
            boundary.raise_pending()
        home_schema.committed(conn, home_schema_after)
        annotation_mutation.flush(conn, annotation_scope)
        from hermes_cli.fact_source_signal import publish_commit
        publish_commit(_main_db_file(conn))
        _run_end_lease.flush(conn, committed=True)  # [daveey] Board lease of a run this txn ended
        # Post-commit torn-extend check — raise now rather than silently corrupt.
        _check_file_length_invariant(conn)
        _local_status_wake.flush(conn)  # [daveey] a park awaiting a card this commit moved re-probes now


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
