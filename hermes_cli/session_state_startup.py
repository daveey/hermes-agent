"""SessionState v2 shadow-mode startup for ``hermes serve``. [daveey]

``session_state.enabled: false`` in config.yaml turns it off. It never creates a state.db: a home without one has no
sessions to track. Startup runs on its own thread beside the server and shutdown off the event loop: the GET/WS
routes answer 503 until the store is installed, and stay there when it fails to start (logged).
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any, Optional

logger = logging.getLogger(__name__)
SEED_LIMIT = 200
SEED_WINDOW_S = 86400.0


def enabled() -> bool:
    """``session_state.enabled`` in config.yaml (default true): the shadow store's rollback switch."""
    try:
        from hermes_cli.config import cfg_get, load_config_readonly

        value = cfg_get(load_config_readonly(), "session_state", "enabled", default=True)
    except (ImportError, OSError, ValueError):
        return True
    return value not in (False, 0, "0", "off", "false", "no")


def start(home: Any = None, *, tick_s: float = 0.1) -> Optional[Any]:
    """Open the profile's state.db, install the process store and its watchers, seed recent sessions."""
    import time
    from pathlib import Path

    from hermes_constants import get_hermes_home
    from hermes_session_state_events import install_watchers
    from hermes_session_state_store import SessionStateStore, install
    from hermes_state import SessionDB

    home = Path(home) if home is not None else get_hermes_home()
    state_path = home / "state.db"
    if not state_path.is_file():
        return None
    db = SessionDB(db_path=state_path)
    store = SessionStateStore(db, home=home, divergence_path=home / "logs" / "session-state-divergence.jsonl")
    try:
        install_watchers(store, state_path=state_path, user_steps_path=home / "user-steps" / "actions.sqlite3")
        # Arm and establish source cursors before seeding: a commit after the seed
        # must not be swallowed as a watcher's first baseline.
        store._capture_sources()
    except BaseException:
        # A store that never starts must not keep native leases or its connection.
        try:
            store.stop()
        finally:
            db.close()
        raise
    if getattr(db, "_aurora_primary", False):
        from hermes_cli import aurora_sessions as _aurora

        rows = _aurora.list_sessions(
            profile_name=db._aurora_profile_name(),
            archived="exclude",
            limit=SEED_LIMIT,
        ).get("sessions") or []
    else:
        rows = db._read_all("SELECT id FROM sessions WHERE outcome_at > ? ORDER BY outcome_at DESC LIMIT ?",
                            (time.time() - SEED_WINDOW_S, SEED_LIMIT))
    for row in rows:
        store.emit_session(str(row["id"]), "seed")
    install(store)
    store.start(tick_s=tick_s)
    return store


def stop(store: Any) -> None:
    from hermes_session_state_store import current, install

    store.stop()
    if current() is store:
        install(None)
    store.db.close()


class _Startup:
    """The store's start on its own thread. A thread cannot be cancelled, so whoever shuts down joins it and stops
    what it installed: an abandoned start would leave a store with native leases and nobody to stop it."""

    def __init__(self) -> None:
        from agent.memory_provider import spawn_context_thread

        self.store: Optional[Any] = None
        self._thread = spawn_context_thread(self._run, name="session-state-startup", daemon=True, passive=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self.store = start()
        except BaseException:  # health: allow BLE001 -- shadow mode never blocks the server's startup
            # BaseException: ``ConfigBackendUnavailable`` is a SystemExit, which a thread drops without a word.
            # Nothing is served from defaults in its place: no store is installed, so the routes stay at 503.
            logger.warning("session state store unavailable", exc_info=True)

    def close(self) -> None:
        self._thread.join()
        if self.store is not None:
            stop(self.store)


@asynccontextmanager
async def lifespan(app: Any):
    """Start the store beside the server, not before it: ``start`` baselines the remote card listing, a strict
    links projection that takes ~10 s on a busy hub and held the listener hand-off behind it. The routes answer
    503 until the store is installed, as they do when it fails to start."""
    startup = _Startup() if enabled() else None
    try:
        yield
    finally:
        if startup is not None:
            closing = asyncio.ensure_future(asyncio.to_thread(startup.close))
            cancelled = False
            while not closing.done():
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError:
                    cancelled = True  # the join and stop still finish: see ``_Startup``
            closing.result()
            if cancelled:
                raise asyncio.CancelledError
