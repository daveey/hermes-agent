"""Skin + config-change watcher: on-disk signatures for skin/pet/cron/sessions/platforms/
pairing/bot-relay state and the broadcast loop that pushes *.changed events. Bodies are
rebound onto server.py's globals at install time (method_ctx.bind_module)."""

from __future__ import annotations

import itertools
import os
from pathlib import Path
import time

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()


def resolve_skin() -> dict:
    return skin_payload(_load_cfg())


def skin_payload(config: dict) -> dict:
    """The ``skin.changed`` / ``gateway.ready`` skin for ``config``'s ``display.skin`` (``{}`` when the
    skin engine fails). Pure of server state: the shared owner calls it under the profile's scope."""
    try:
        from hermes_cli.skin_engine import init_skin_from_config, get_active_skin
        init_skin_from_config(config)
        skin = get_active_skin()
        # light/dark are paired palettes: the TUI prefers the block matching terminal polarity.
        return {
            "name": skin.name, "colors": skin.colors,
            "light_colors": skin.light_colors, "dark_colors": skin.dark_colors,
            "branding": skin.branding, "banner_logo": skin.banner_logo,
            "banner_hero": skin.banner_hero, "tool_prefix": skin.tool_prefix,
            "help_header": (skin.branding or {}).get("help_header", ""),
            # Raw user CSS for the desktop GUI's <style> tag (32 KiB cap in the skin engine).
            "customCSS": skin.custom_css}
    except Exception:  # health: allow BLE001 -- moved unchanged from resolve_skin (main keeps the same handler): a broken skin file boots the default theme
        return {}


# (name, user-file mtime) of the last skin broadcast: ``skin.changed`` fires on a name
# switch OR a live color edit of the active skin, and nothing else.
_last_skin_sig: tuple[str, float | None] | None = None


def _watcher_home() -> Path:
    """Active profile home for the change watcher's signature probes."""
    override = get_hermes_home_override()
    return Path(override if isinstance(override, str) and override else _hermes_home)


def _watcher_mtime_ns(path: Path):
    """``st_mtime_ns`` of ``path``, or None when it cannot be stat'ed."""
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _home_mtime_ns(*parts: str):
    return _watcher_mtime_ns(_watcher_home().joinpath(*parts))


def _newest_mtime_ns(paths) -> int | None:
    """Max ``st_mtime_ns`` across ``paths`` (unstat-able ignored); None when none stat'ed."""
    return max((m for m in map(_watcher_mtime_ns, paths) if m is not None), default=None)


def _files_sig(paths) -> tuple:
    """Sorted ``(path, mtime_ns, size)`` per stat-able file in ``paths``.

    For multi-file signatures, unlike a newest-mtime max: a file added, removed or rewritten in
    the same timestamp tick as the current newest one (coarse-mtime filesystems) still moves it.
    """
    entries = []
    for path in paths:
        with contextlib.suppress(OSError):
            st = path.stat()
            entries.append((str(path), st.st_mtime_ns, st.st_size))
    return tuple(sorted(entries))


def _skin_sig() -> tuple[str, float | None]:
    """(active skin name, its user-file mtime). Built-ins have no file, so only
    their name moves; a user skin's mtime lets an in-place color edit repaint too."""
    name = str((_load_cfg().get("display") or {}).get("skin") or "default")
    try:
        return name, (_watcher_home() / "skins" / f"{name}.yaml").stat().st_mtime
    except OSError:
        return name, None


# A multiplexed gateway serves other profiles' TUIs from this one watcher thread (no profile
# override): their baselines live here, keyed by home, and their repaints go to their own peers only
# (main ran one gateway per profile, so a work TUI never saw the launch home's skin).
_skin_sig_by_home: dict[str, tuple[str, float | None]] = {}


def _skin_home_for(profile_id) -> str | None:
    """The profile home a peer's skin follows, or None for the launch home (the ambient scope)."""
    with contextlib.suppress(Exception):
        home = Path(str(profile_id))
        if home.is_absolute() and home.is_dir() and home.resolve() != Path(_hermes_home).resolve():
            return str(home)
    return None


def _under_home(home: str, fn):
    token = set_hermes_home_override(home)
    try:
        return fn()
    finally:
        reset_hermes_home_override(token)


def _note_skin_broadcast() -> None:
    """Sync the baseline after the /skin RPC emits so the watcher doesn't re-broadcast it."""
    global _last_skin_sig
    with contextlib.suppress(Exception):
        if home := _skin_home_for(get_hermes_home_override()):
            _skin_sig_by_home[home] = _skin_sig()
        else:
            _last_skin_sig = _skin_sig()


def _skin_peers_by_home() -> dict[str, list]:
    with _live_transports_lock:
        targets = list(_live_transports)
    peers: dict[str, list] = {}
    for transport in targets:
        if home := getattr(transport, "skin_home", None):
            peers.setdefault(home, []).append(transport)
    return peers


def _broadcast_skin_if_changed() -> None:
    """Emit ``skin.changed`` when the active skin moved, via the SAME live path as
    ``/skin`` so every surface repaints. The check is a dict lookup + one stat per home."""
    global _last_skin_sig
    by_home = _skin_peers_by_home()
    with contextlib.suppress(Exception):
        sig = _skin_sig()
        if sig != _last_skin_sig:
            _last_skin_sig = sig
            _broadcast_global_event("skin.changed", resolve_skin(),
                                    skip={peer for peers in by_home.values() for peer in peers})
    for home, peers in by_home.items():
        with contextlib.suppress(Exception):
            sig = _under_home(home, _skin_sig)
            seen = _skin_sig_by_home.get(home)
            _skin_sig_by_home[home] = sig
            if seen is None or sig == seen:
                continue  # first sight seeds: the attach's runtime.describe already carried this skin
            frame = _event_frame("skin.changed", "", _under_home(home, resolve_skin))
            for peer in peers:
                with contextlib.suppress(Exception):
                    peer.write(frame)


def _active_pet():
    """(pet, scale) when an enabled pet with an existing sheet is selected, else None."""
    enabled, pet, scale = _pet_active_selection()
    return (pet, scale) if enabled and pet is not None and pet.exists else None


def _pet_sig() -> tuple:
    """(slug, spritesheet revision, scale) of the active pet — ("off",) when none."""
    display = _load_cfg().get("display") or {}
    pet_cfg = display.get("pet") if isinstance(display.get("pet"), dict) else {}
    if not pet_cfg or not is_truthy_value(pet_cfg.get("enabled"), default=False):
        return ("off",)
    try:
        if active := _active_pet():
            pet, scale = active
            return (pet.slug, _pet_sheet_revision(pet.spritesheet), scale)
    except Exception:
        pass
    return ("off",)


def _pet_changed_payload() -> dict:
    """``pet.info.meta``-shaped payload so the renderer can decide whether to refetch sprites."""
    try:
        if active := _active_pet():
            pet, scale = active
            return {"enabled": True, "slug": pet.slug, "displayName": pet.display_name,
                    "scale": scale, "spritesheetRevision": _pet_sheet_revision(pet.spritesheet)}
    except Exception:
        pass
    return {"enabled": False}


# last_activity_at / _description are left out on purpose: the session activity heartbeat restamps
# them mid-turn and on idle ticks, so hashing them re-fired sessions.changed every heartbeat window
# (#98005). Liveness comes from session.active_list, and a real turn still moves message_count.
from hermes_state_projection import SESSION_SIGNATURE_FIELDS as _SESSION_SIGNATURE_FIELDS
# path -> (published SQLite commit key, session-table digest). A retained observer
# avoids reopening unchanged stores and sees WAL commits after their frames publish.
_sessions_db_sig_cache: dict[str, tuple[object, tuple | None]] = {}
# A busy fleet commits to state.db continuously, so the mtime guard alone re-digests every
# session row (thousands) on nearly every 0.5 s pass. Re-digest a moved db at most this often;
# the cached mtime stays stale in between, so the change is still seen on the trailing edge.
SESSION_DIGEST_MIN_S = 3.0
_sessions_digest_at: dict[str, float] = {}
_sessions_db_identity: dict[str, tuple[int, int]] = {}


_MTIME_FALLBACK = "mtime-fallback"


def _db_content_sig(db_path: Path, cache: dict, read, *, fallback=lambda mtime: None):
    """``read(conn, key)`` over the store's kept read-only connection (``tui_gateway.watch_store``), cached behind
    its commit key (file identity + ``PRAGMA data_version``) so a watch pass is one PRAGMA until a commit
    publishes. Card J (t_01a1d563324d7e8e): reopening the store on every DB/WAL mtime move cost a schema parse and
    a tracked open/close on nearly every 0.5 s pass. ``read`` returns ``(signature, is_fallback)``. A failed read
    after a good answer keeps it and leaves the cached key stale so the next pass re-reads (answer -> fallback ->
    answer would broadcast twice); otherwise the answer is ``fallback(DB/WAL mtime)``. Session stores use
    :func:`_session_db_content_sig` (projection revision + digest throttle) instead. [daveey]"""
    from hermes_cli.aurora_sessions import is_aurora_primary_enabled, is_sqlite_session_db_path
    if is_aurora_primary_enabled() and is_sqlite_session_db_path(db_path):
        return None
    from tui_gateway import watch_store
    cache_key = str(db_path)
    cached = cache.get(cache_key)
    if not db_path.exists():
        watch_store.forget(db_path)
        cache[cache_key] = (_RACY_MTIME, None, True)
        return None
    try:
        with watch_store.observed(db_path) as (key, conn):
            if key is not watch_store.TRANSIENT and cached is not None and cached[0] == key:
                return cached[1]
            signature, is_fallback = read(conn, key)
    except Exception:  # health: allow BLE001 -- any failed read (busy, locked, foreign schema) falls back like a busy one
        if cached is not None and not cached[2]:
            return cached[1]
        key = _RACY_MTIME  # never equal: the next pass reads again
        signature, is_fallback = fallback(_newest_mtime_ns((db_path, db_path.with_name(f"{db_path.name}-wal")))), True
    cache[cache_key] = (key, signature, is_fallback)
    return signature


def _session_digest(conn, available: set, mtime) -> tuple:
    """The legacy content digest of a store without the projection triggers (every session row)."""
    import hashlib
    fields = tuple(field for field in _SESSION_SIGNATURE_FIELDS if field in available)
    if not fields:
        from tui_gateway import watch_store
        if mtime is watch_store.TRANSIENT:
            # No durable revision and no sessions to digest. Only this foreign-schema
            # fallback scans the full image, within the caller's snapshot and throttle.
            # Connection generations churn; fresh data_version counters miss commits.
            mtime = hashlib.blake2b(conn.serialize(), digest_size=32).digest()
        return ("mtime-fallback", mtime)
    order = " ORDER BY id" if "id" in available else ""
    digest = hashlib.blake2b(digest_size=16)
    for row in conn.execute(f"SELECT {', '.join(fields)} FROM sessions{order}"):
        digest.update(repr(tuple(row)).encode("utf-8", "backslashreplace"))
        digest.update(b"\0")
    return (fields, digest.digest())


def _aurora_session_sig_rows(rows) -> tuple:
    """Stable Aurora session signature rows.

    ``last_active`` / ``last_activity_at`` is omitted and rows are sorted by id
    (same invariant as ``_SESSION_SIGNATURE_FIELDS``): heartbeat restamps that
    reorder ``last_activity_at`` must not re-fire ``sessions.changed`` (#98005).
    """
    return tuple(
        sorted(
            (
                str(r.get("id") or ""),
                str(r.get("profile_name") or r.get("profile") or "default"),
                int(r.get("message_count") or 0),
                str(r.get("title") or ""),
                bool(r.get("archived")),
                bool(r.get("pinned")),
                bool(r.get("hidden")),
            )
            for r in (rows or ())
        )
    )


def _session_db_content_sig(db_path: Path):
    """Read the transactional projection revision, or digest a legacy store.

    Upgraded stores use bounded schema/meta probes after writes, independent of
    the legacy digest throttle. An unchanged store costs one ``PRAGMA data_version``
    on its kept connection (``tui_gateway.watch_store``; card J). The file
    identity distinguishes replacements whose counters happen to be equal.
    Stores without the complete trigger capability retain the content fallback.
    """
    from hermes_cli.aurora_sessions import (
        is_aurora_primary_enabled,
        is_sqlite_session_db_path,
        list_sessions,
        profile_name_for_state_path,
    )
    if is_aurora_primary_enabled() and is_sqlite_session_db_path(db_path):
        profile = profile_name_for_state_path(db_path)
        cache_key = f"aurora:{profile}"
        cached = _sessions_db_sig_cache.get(cache_key)
        now = time.monotonic()
        if (
            cached is not None
            and cached[1] is not None
            and SESSION_DIGEST_MIN_S > 0
            and now - _sessions_digest_at.get(cache_key, -SESSION_DIGEST_MIN_S) < SESSION_DIGEST_MIN_S
        ):
            return cached[1]
        try:
            res = list_sessions(profile_name=profile, limit=5, order="last_activity", archived="all")
            sig = (
                "aurora",
                profile,
                int((res or {}).get("total") or 0),
                _aurora_session_sig_rows((res or {}).get("sessions") or ()),
            )
            _sessions_db_sig_cache[cache_key] = ("aurora", sig)
            _sessions_digest_at[cache_key] = now
            return sig
        except (RuntimeError, OSError, ValueError, TypeError):
            logger.debug("aurora session sig failed profile=%s", profile, exc_info=True)
            if cached is not None and cached[1] is not None:
                return cached[1]
            return None
    from tui_gateway import watch_store

    cache_key = str(db_path)
    cached = _sessions_db_sig_cache.get(cache_key)
    try:
        stat = db_path.stat()
        identity = (stat.st_dev, stat.st_ino)
    except OSError:
        _sessions_db_sig_cache.pop(cache_key, None)
        watch_store.forget(db_path)
        return None
    previous_identity = _sessions_db_identity.get(cache_key)
    if previous_identity != identity:
        cached = None
        _sessions_db_sig_cache.pop(cache_key, None)
    _sessions_db_identity[cache_key] = identity
    revision_cached = cached is not None and cached[1] is not None and cached[1][0] == "revision"
    now = time.monotonic()
    key = None
    try:
        with watch_store.observed(db_path) as (key, conn):
            if key is not watch_store.TRANSIENT and cached is not None and cached[0] == key:
                return cached[1]
            if (not revision_cached and cached is not None and cached[1] is not None
                    and now - _sessions_digest_at.get(cache_key, -SESSION_DIGEST_MIN_S) < SESSION_DIGEST_MIN_S):
                return cached[1]  # cached key stays stale: the change is still seen on the trailing edge
            from hermes_state_projection import session_projection_revision
            conn.execute("BEGIN")
            try:
                revision = session_projection_revision(conn)
                if revision is not None:
                    signature = ("revision", identity, revision)
                    _sessions_db_sig_cache[cache_key] = (key, signature)
                    return signature
                available = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
                signature = _session_digest(conn, available, key)
            finally:
                conn.execute("COMMIT")
    except Exception:  # health: allow BLE001 -- busy/locked/foreign store: fall back like a busy read
        # A busy/locked read after a good one keeps the last digest and leaves the cached key
        # stale so the next pass re-reads: digest -> mtime -> digest would broadcast twice.
        if cached is not None and cached[1] is not None and cached[1][0] != "mtime-fallback":
            return cached[1]
        key = None
        signature = ("mtime-fallback", _newest_mtime_ns((db_path, db_path.with_name(f"{db_path.name}-wal"))))
    _sessions_db_sig_cache[cache_key] = (key, signature)
    _sessions_digest_at[cache_key] = now
    return signature


# A cache key no commit key equals: a store that was missing or failed to read is read again next pass.
_RACY_MTIME = object()


def _watched_homes() -> tuple[Path, ...]:
    """The watcher home and every sibling profile home this gateway serves."""
    return (_watcher_home(), *_served_profile_homes)


def _sessions_sig():
    """Session-table content across the active and served profile stores.

    Messaging-gateway turns and cron runs are written by other processes that
    never touch this gateway's transports, so their session rows are the shared
    change signal. Hashing only those rows avoids false Desktop refreshes from
    unrelated state.db writes such as gateway heartbeats.
    """
    from hermes_cli.aurora_sessions import is_aurora_primary_enabled, list_sessions
    if is_aurora_primary_enabled():
        cache_key = "aurora:all"
        cached = _sessions_db_sig_cache.get(cache_key)
        now = time.monotonic()
        if (
            cached is not None
            and cached[1] is not None
            and SESSION_DIGEST_MIN_S > 0
            and now - _sessions_digest_at.get(cache_key, -SESSION_DIGEST_MIN_S) < SESSION_DIGEST_MIN_S
        ):
            return cached[1]
        try:
            # Collapse per-profile fan-out (13 HTTP calls / 0.5s) into one
            # cross-profile poll throttled to SESSION_DIGEST_MIN_S.
            res = list_sessions(profile_name=None, limit=20, order="last_activity", archived="all")
            totals = tuple(
                sorted((str(k), int(v)) for k, v in ((res or {}).get("profile_totals") or {}).items())
            )
            sig = (
                "aurora-all",
                totals,
                int((res or {}).get("total") or 0),
                _aurora_session_sig_rows((res or {}).get("sessions") or ()),
            )
            _sessions_db_sig_cache[cache_key] = ("aurora-all", sig)
            _sessions_digest_at[cache_key] = now
            return sig
        except (RuntimeError, OSError, ValueError, TypeError):
            logger.debug("aurora all-sessions sig failed", exc_info=True)
            if cached is not None and cached[1] is not None:
                return cached[1]
            return None
    return tuple(
        _session_db_content_sig(root / "state.db")
        for root in _watched_homes()
    )


def _projects_sig():
    """Per-file stat signature of projects.db (+ WAL) for the watcher home and every served
    sibling profile. The CLI and other windows write projects.db directly — nothing in
    their process touches this gateway's transports — so the file is the only shared
    signal, exactly like state.db (#53046, #56757)."""
    return _files_sig(
        root / name
        for root in _watched_homes()
        for name in ("projects.db", "projects.db-wal"))


def _watcher_entries(root: Path) -> tuple:
    """Cache membership only; the signature still stats files for in-place edits."""
    from utils_directory_snapshot import directory_snapshot
    try:
        _mtime, entries = directory_snapshot(root)
        return tuple(root / name for name, _is_dir in entries)
    except OSError:
        return ()


def _pairing_sig():
    """Per-file stat signature of every profile's pairing ledgers (legacy ``pairing/`` and
    ``platforms/pairing/``): the gateway process writes pending codes, so the files are the only
    shared signal (a pairing request moves nothing in gateway_state.json)."""
    entries = []
    for root in _pairing_roots(_watcher_home()):
        with contextlib.suppress(OSError):
            # Only the ledgers: _rate_limits.json moves on every unauthorized DM.
            entries += [
                e for e in _watcher_entries(root) if e.name.endswith(("-pending.json", "-approved.json"))]
    return _files_sig(entries)


# Live-profile pairing roots, cached on (home, ``profiles/`` dir mtime) with a TTL. The liveness
# probe costs ~14 stats per profile; on the 2 s tick that was the watcher's share of the idle
# profile-tree burn (#114041 §2/§3). The profile SET only moves when a dir is added or removed —
# which bumps the parent's mtime — while a marker/tombstone landing inside one is caught by the TTL.
_PAIRING_ROOTS_TTL_S = 30.0
_pairing_roots_cache: tuple[Path, int | None, float, list] | None = None


def _pairing_roots(home: Path) -> list:
    global _pairing_roots_cache
    profiles_dir = home / "profiles"
    dir_mtime, now = _watcher_mtime_ns(profiles_dir), time.monotonic()
    cached = _pairing_roots_cache
    if cached is not None and cached[0] == home and cached[1] == dir_mtime and now - cached[2] < _PAIRING_ROOTS_TTL_S:
        return cached[3]
    from hermes_constants import named_profile_is_live
    roots = [home / "pairing", home / "platforms" / "pairing"]
    with contextlib.suppress(OSError):
        for profile_dir in profiles_dir.iterdir():
            if named_profile_is_live(profile_dir):
                roots += [profile_dir / "pairing", profile_dir / "platforms" / "pairing"]
    _pairing_roots_cache = (home, dir_mtime, now, roots)
    return roots


# Newest outbox-envelope mtime EVER seen (monotone): a drain empties the outbox,
# and falling back to None would fire a spurious pending event after every drain.
_bot_relay_outbox_seen = 0


def _bot_relay_outbox_sig():
    """Newest mtime across pending bot-relay outbox envelopes (monotone). Written by the AGENT
    process, so the files are the only shared signal; the Desktop reacts with a debounced drain.

    Envelopes are written by the AGENT process (``message_agent`` → ``tools.bot_relay.enqueue_envelope``) —
    a different process that never touches this gateway's transports — so the files are the only shared
    signal, exactly like the pairing store. See #92760, #93091.
    """
    global _bot_relay_outbox_seen
    home = _watcher_home()
    root = home.parent.parent if home.parent.name == "profiles" else home
    with contextlib.suppress(OSError):
        for entry in _watcher_entries(root / "bot_relay" / "outbox"):
            if entry.name.endswith(".json"):
                _bot_relay_outbox_seen = max(_bot_relay_outbox_seen, _watcher_mtime_ns(entry) or 0)
    return _bot_relay_outbox_seen or None


def _room_rows_sig(conn, _mtime) -> dict:
    """Per live room in one store: what ``groups.log`` and ``groups.state`` read from it."""
    from gateway.hosted_room_driver import room_change_rows
    return room_change_rows(conn), False


_room_store_sig_cache: dict[str, tuple[object, dict | None, bool]] = {}
# str(path) -> ((dev, ino), Path.resolve()). Resolving every store each 0.5 s pass was an lstat per path component
# (a fifth of the groups watch on the hub, card J); one stat proves the path still names the same file.
_resolved_paths: dict[str, tuple[tuple[int, int], Path]] = {}


def _resolved(path) -> Path:
    """``Path(path).resolve()``, reused while ``path`` still names the same file (dev, ino)."""
    key = str(path)
    try:
        st = os.stat(key)
    except OSError:
        return Path(key).resolve()
    ident = (st.st_dev, st.st_ino)
    hit = _resolved_paths.get(key)
    if hit is not None and hit[0] == ident:
        return hit[1]
    real = Path(key).resolve()
    if len(_resolved_paths) >= 256:
        _resolved_paths.clear()
    _resolved_paths[key] = (ident, real)
    return real


def _groups_sig() -> dict:
    """``{room_id: signature}`` across every room store this process serves (each room service's store,
    each served home's session store, the install's shared room store) plus the status only this
    process holds: each service's ``live_status_sig`` (approvals, route states, stalls, blocked rooms) and
    member progress (``live_progress``: tool, live confirmation, progress), signed once. Key ``""`` is
    process-wide (a worker started or stopped). Cron, the CLI and other gateways append to
    these stores from their own processes, so the files are the shared signal."""
    from gateway.hosted_rooms import default_db_path
    from tui_gateway.hosted_room_service import live_room_services
    services = live_room_services()
    stores = {_resolved(path): None for path in (
        *(root / "state.db" for root in _watched_homes()), default_db_path(),
        *(service.db_path for service in services))}
    rooms: dict[str, list] = {}
    for store in stores:
        for room_id, part in (_db_content_sig(store, _room_store_sig_cache, _room_rows_sig) or {}).items():
            rooms.setdefault(room_id, []).append((str(store), part))
    for service in services:
        with contextlib.suppress(Exception):  # health: allow BLE001 -- one broken service must not blind the rest
            for room_id, part in service.live_status_sig().items():
                rooms.setdefault(room_id, []).append(("live", part))
    # Member progress is one process-wide map that every service's status reads: signed once.
    from tui_gateway.hosted_room_member_activity import live_progress
    for room_id, *progress in live_progress():
        rooms.setdefault(room_id, []).append(("progress", *progress))
    # Each part starts with its kind and a key unique within the room (store path, "live", "progress" + task):
    # plain tuple order, no repr per part per tick.
    return {room_id: tuple(sorted(parts)) for room_id, parts in rooms.items()}


_groups_woken_heads: dict[str, dict] = {}


def _wake_room_drivers() -> None:
    """Wake the room service whose store holds a room whose log grew, so a post another process appended
    (a cron job, the CLI) is answered now instead of at the driver's 5 s idle poll. Only ``next_seq``
    counts: task and status moves are the driver's own. Its own appends wake it once more (one empty
    pass, at most one per watch tick); ``wakeup`` only sets an event. Reads the store signatures the
    groups watch already cached: no store access of its own."""
    from tui_gateway.hosted_room_service import live_room_services
    heads = {store: {room_id: part.next_seq for room_id, part in rows.items()}
             for store, (_mtime, rows, _fallback) in _room_store_sig_cache.items() if rows}
    moved = {store for store, rooms in heads.items() if _groups_woken_heads.get(store, rooms) != rooms}
    _groups_woken_heads.clear()
    _groups_woken_heads.update(heads)
    for service in live_room_services():
        with contextlib.suppress(Exception):  # health: allow BLE001 -- a stopped service must not stop the watcher
            if str(_resolved(service.db_path)) in moved:
                service.wakeup()


# One ``groups.changed`` frame goes to every socket a window holds open to this process; its id (this process's
# replay epoch, the token gateway.ready already carries, + a counter) tells a view that a copy is one it already
# read for, and nothing else.
_groups_broadcast_count = itertools.count(1)


def _groups_changed_payload(before: dict, after: dict) -> dict:
    """``{"room_ids": [...]}``: the rooms whose log or status moved since the last broadcast, so an open
    view of another room does not re-read. No ``room_ids`` (every view refreshes) when process-wide state
    moved. ``broadcast_id`` names this one broadcast, unique per process lifetime."""
    moved = {room_id for room_id in before.keys() | after.keys() if before.get(room_id) != after.get(room_id)}
    scope = {} if "" in moved else {"room_ids": sorted(moved)}
    from tui_gateway.event_replay import replay_epoch
    return {**scope, "broadcast_id": f"{replay_epoch()}:{next(_groups_broadcast_count)}"}


# [daveey] ``sessions.moved``: which sessions got new message rows, so the Desktop extends its cached transcript
# tails by push instead of polling the hub listing. The signature is each watched store's highest message id (one
# indexed MAX behind the kept observer's commit key: an unchanged store costs one PRAGMA); the payload reads the
# rows between the last broadcast's cursor and this one, so a floored window loses nothing.
_sessions_moved_cursor_cache: dict[str, tuple[object, object, bool]] = {}
# One frame names at most this many sessions (the newest movers); a longer burst is the listing's job.
SESSIONS_MOVED_MAX = 500


def _messages_cursor(conn, _key):
    row = conn.execute("SELECT MAX(id) FROM messages").fetchone()
    return int(row[0] or 0) if row is not None else 0, False


def _sessions_moved_sig() -> tuple:
    """``((home, highest message id | None), ...)`` across the watched stores."""
    return tuple((str(root), _db_content_sig(root / "state.db", _sessions_moved_cursor_cache, _messages_cursor))
                 for root in _watched_homes())


def _home_profile_name(home: Path) -> str:
    with contextlib.suppress(Exception):  # health: allow BLE001 -- a profile probe must not cost the frame
        from gateway.host_attach import profile_name_for_home
        return profile_name_for_home(home)
    return home.name if home.parent.name == "profiles" else "default"


def _moved_sessions(home: Path, start: int, end: int) -> list[dict]:
    """The sessions of ``home``'s store with message rows in ``(start, end]``, newest mover first:
    ``{id, profile, message_count, activity, last_message_id, parent_session_id}``. ``activity`` is the hub
    listing's own definition (``COALESCE(last_activity_at, started_at)``) so a cache stamped from a push and the
    listing agree."""
    from hermes_cli.aurora_sessions import is_aurora_primary_enabled
    if is_aurora_primary_enabled():
        return []
    from tui_gateway import watch_store
    with watch_store.observed(home / "state.db") as (_key, conn):
        conn.execute("BEGIN")
        try:
            moved = conn.execute(
                "SELECT session_id, MAX(id) AS last_id FROM messages WHERE id > ? AND id <= ? "
                "GROUP BY session_id ORDER BY last_id DESC LIMIT ?", (start, end, SESSIONS_MOVED_MAX)).fetchall()
            if not moved:
                return []
            have = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}

            def pick(col: str, alt: str = "NULL") -> str:
                return col if col in have else alt
            activity = ("COALESCE(last_activity_at, started_at)" if {"last_activity_at", "started_at"} <= have
                        else pick("started_at"))
            internal = ("json_extract(CASE WHEN json_valid(model_config) THEN model_config END, '$._delegate_from') "
                        "IS NOT NULL" if "model_config" in have else "0")
            ids = [row[0] for row in moved]
            rows = {row[0]: row for row in conn.execute(
                f"SELECT id, {pick('message_count')}, {activity}, {pick('profile_name')}, "
                f"{pick('parent_session_id')}, {pick('hidden', '0')}, LOWER(COALESCE({pick('source')}, '')), "
                f"{internal} FROM sessions WHERE id IN ({', '.join('?' for _ in ids)})", ids)}
        finally:
            conn.execute("COMMIT")
    fallback_profile = _home_profile_name(home)
    out = []
    for session_id, last_id in moved:
        row = rows.get(session_id)
        if row is None or _not_listed(row):
            continue
        out.append({
            "id": session_id, "profile": (row[3] if row is not None and row[3] else fallback_profile),
            "message_count": row[1] if row is not None else None,
            "activity": row[2] if row is not None else None,
            "last_message_id": int(last_id),
            "parent_session_id": row[4] if row is not None else None})
    return out


# Sources the session listings never show (a tool-run or subagent transcript): a push about one widens the
# broadcast past what any client lists. Hidden rows and delegate children are dropped the same way.
_UNLISTED_SOURCES = frozenset({"tool", "subagent"})


def _not_listed(row) -> bool:
    return bool(row[5]) or row[6] in _UNLISTED_SOURCES or bool(row[7])


class _SettledSig:
    """A 4th-slot result that also names the signature to remember: a part it could not read stays at its old
    value, so the next pass reads that range again instead of skipping it."""

    __slots__ = ("payload", "sig")

    def __init__(self, payload, sig):
        self.payload, self.sig = payload, sig


def _sessions_moved_payload(before: tuple, after: tuple) -> _SettledSig:
    """``{"sessions": [...]}`` for every store whose cursor advanced (None payload, no frame, when none did; a
    store seen for the first time, replaced or restored to a lower id seeds its cursor silently). A store whose
    cursor read or row read failed keeps its previous cursor in the settled signature, so its rows go out on a
    later pass rather than never."""
    prior = dict(before or ())
    moved: list[dict] = []
    settled = []
    for home, cursor in after:
        start = prior.get(home)
        if start is not None and cursor is None:
            settled.append((home, start))  # unreadable now: keep the range for the next pass
            continue
        settled.append((home, cursor))
        if start is None or cursor <= start:
            continue
        try:
            moved += _moved_sessions(Path(home), start, cursor)
        except Exception:  # health: allow BLE001 -- busy/foreign store: retried from the same cursor next pass
            logger.debug("sessions.moved read failed home=%s", home, exc_info=True)
            settled[-1] = (home, start)
    moved.sort(key=lambda entry: entry["last_message_id"], reverse=True)
    return _SettledSig({"sessions": moved[:SESSIONS_MOVED_MAX]} if moved else None, tuple(settled))


def _skills_sig():
    """The skill roots' stat signature for every scope a session resolved commands in (each profile
    home and session repo, not only the launch one: ``agent.skill_commands.published_scopes_signature``):
    a skill installed or removed from another terminal (``hermes skills install``, a dropped SKILL.md,
    nested under a category) moves it, and attached clients refetch ``commands.catalog`` from this
    gateway instead of rescanning disk."""
    from agent.skill_commands import published_scopes_signature
    return published_scopes_signature()


# event → (check interval, signature fn, payload fn). Signatures are stat-cheap; the interval
# keeps pricier probes (pet resolves the sheet off disk) off the 0.5s tick. cron/jobs.json
# moves on edits AND scheduler ticks; gateway_state.json is where the messaging gateway
# persists platform connect/disconnect/health (the Messaging page's status signal).
_CHANGE_WATCHES: dict[str, tuple[float, Any, Any] | tuple[float, Any, Any, Any]] = {
    "pet.changed": (2.0, _pet_sig, _pet_changed_payload),
    "cron.changed": (1.0, lambda: _home_mtime_ns("cron", "jobs.json"), dict),
    "sessions.changed": (0.5, _sessions_sig, dict),
    # Projects created/switched by CLI or agent tooling write projects.db without any
    # state.db movement, so sessions.changed never fires and the desktop Projects
    # sidebar goes stale until a manual refresh (#56757).
    "platforms.changed": (2.0, lambda: _home_mtime_ns("gateway_state.json"), dict),
    "projects.changed": (2.0, _projects_sig, dict),
    "pairing.changed": (2.0, _pairing_sig, dict),
    "skills.changed": (2.0, _skills_sig, dict),
    # 1s so a queued DM envelope reaches the Desktop's push-triggered drain fast.
    "bot_relay.outbox.pending": (1.0, _bot_relay_outbox_sig, dict),
    # An open room view re-reads its log delta + status on this; its slow poll is only the backstop.
    # Its payload names what moved: an optional 4th slot, ``fn(previous broadcast signature, current one)``.
    "groups.changed": (0.5, _groups_sig, dict, _groups_changed_payload),
    # The sessions whose message rows moved since the last frame (ids, counts, newest row id): the Desktop's
    # transcript cache fetches just those rows. A 4th-slot payload of None sends nothing.
    "sessions.moved": (0.5, _sessions_moved_sig, dict, _sessions_moved_payload)}

# state.db moves on every append of a streaming turn and gateway_state.json on
# in-flight bookkeeping; the floor coalesces bursts to one broadcast per window,
# trailing edge included (a floored change keeps its old signature, re-fires later).
_CHANGE_BROADCAST_FLOOR_S = {"sessions.changed": 2.0, "platforms.changed": 5.0, "groups.changed": 1.0,
                             "sessions.moved": 1.0}

_change_sigs: dict[str, Any] = {}
_change_checked_at: dict[str, float] = {}
_change_broadcast_at: dict[str, float] = {}


def _broadcast_watched_changes(now: float | None = None) -> None:
    """One pass: recompute due signatures, broadcast events whose signature moved.
    First sighting seeds silently so a gateway boot never fires a refresh storm. Each signature read is a
    ``change_watcher/<event>`` pass (loop_accounting)."""
    from hermes_cli import loop_accounting
    now = time.monotonic() if now is None else now
    for event, (interval, sig_fn, payload_fn, *diff_fn) in _CHANGE_WATCHES.items():
        if now - _change_checked_at.get(event, -interval) < interval:
            continue
        _change_checked_at[event] = now
        try:
            with loop_accounting.pass_(f"change_watcher/{event}"):
                sig = sig_fn()
        except Exception:
            continue
        if event not in _change_sigs:
            _change_sigs[event] = sig
            continue
        floor = _CHANGE_BROADCAST_FLOOR_S.get(event, 0.0)
        if sig == _change_sigs[event]:
            continue
        if floor and now - _change_broadcast_at.get(event, -floor) < floor:
            continue  # floored: old signature stays so it re-fires when the window opens
        before, _change_sigs[event] = _change_sigs[event], sig
        with contextlib.suppress(Exception):
            payload = diff_fn[0](before, sig) if diff_fn else payload_fn()
            if isinstance(payload, _SettledSig):
                _change_sigs[event], payload = payload.sig, payload.payload
            if payload is None:
                continue  # the move carried nothing to tell (sessions.moved: no rows in range)
            _change_broadcast_at[event] = now
            _broadcast_global_event(event, payload)


_skin_watcher_started = False


def _ensure_skin_watcher() -> None:
    """Start the process's one change watcher (named for its original skin-only duty): cheap
    on-disk signatures → broadcast events, so changes go live without client polling. Idempotent."""
    global _skin_watcher_started
    if _skin_watcher_started:
        return
    _skin_watcher_started = True
    _note_skin_broadcast()  # seed the baseline so only a real change repaints

    def _loop() -> None:
        from hermes_cli import loop_accounting
        while True:
            time.sleep(0.5)
            with loop_accounting.pass_("change_watcher.pass"):
                _broadcast_skin_if_changed()
                _broadcast_watched_changes()
            # A failed wake must never end this thread: every push (skin, sessions, groups...) runs on it.
            with contextlib.suppress(Exception):  # health: allow BLE001 -- the driver's own idle poll still runs
                _wake_room_drivers()
    threading.Thread(target=_loop, name="hermes-change-watcher", daemon=True).start()


def register(server) -> None:
    """Publish this module's helpers + handlers onto ``server``, rebound to its globals."""
    bind_module(globals(), server, skip=("_",))
