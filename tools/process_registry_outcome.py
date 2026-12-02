"""Non-blocking session outcome refresh notifications for process spawn/exit transitions."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

_state_lock = threading.Lock()
_dirty: dict[str, str] = {}
_active_sids: set[str] = set()
_idle_events: dict[str, threading.Event] = {}


def owner_session_id(session: Any) -> Optional[str]:
    """Return the owning stored session id for a ``ProcessSession``, or ``None``."""
    parent = str(getattr(session, "parent_session_id", None) or "").strip()
    if parent:
        return parent
    for attr in ("session_key", "owner_task_id", "task_id"):
        raw = str(getattr(session, attr, None) or "").strip()
        if raw.startswith("session:"):
            sid = raw[len("session:") :].strip()
            if sid:
                return sid
    return None


def _refresh_one(sid: str, trigger: str) -> None:
    from agent.safe_worker_policy import _current_policy
    import hermes_state_outcome as hso
    from hermes_cli.aurora_sessions import is_aurora_primary_enabled
    from hermes_state import _default_db_path

    refresh_fn = getattr(hso, "refresh_outcome", None)
    if not callable(refresh_fn):
        return
    is_real_fn = (
        getattr(refresh_fn, "__module__", None) == "hermes_state_outcome"
        and getattr(refresh_fn, "__qualname__", None) == "refresh_outcome"
    )
    if is_real_fn and not is_aurora_primary_enabled():
        # Managed workers must never open SQLite state.db directly (their owner gateway owns state.db).
        if _current_policy() is not None or not _default_db_path().is_file():
            return
    try:
        refresh_fn(sid, trigger)
    except (ValueError, LookupError):
        logger.debug("process outcome refresh (%s) skipped for session %s", trigger, sid, exc_info=True)
    except Exception:  # health: allow BLE001 -- best-effort background refresh must never crash process registry
        logger.warning("process outcome refresh (%s) failed for %s", trigger, sid, exc_info=True)


def _clear_active_locked(sid: str) -> None:
    _active_sids.discard(sid)
    ev = _idle_events.pop(sid, None)
    if ev is not None:
        ev.set()


def _drain_session(sid: str) -> None:
    try:
        while True:
            with _state_lock:
                trig = _dirty.pop(sid, None)
                if trig is None:
                    _clear_active_locked(sid)
                    return
            _refresh_one(sid, trig)
    except Exception:  # health: allow BLE001 -- always clear active state before worker exit
        with _state_lock:
            _dirty.pop(sid, None)
            _clear_active_locked(sid)
        logger.warning("process outcome drain aborted for %s", sid, exc_info=True)


def notify_process_outcome(session: Any, trigger: str = "notice") -> Optional[str]:
    """Queue a coalesced background outcome refresh for ``session``'s owner session."""
    sid = owner_session_id(session)
    if not sid:
        return None
    with _state_lock:
        _dirty[sid] = trigger
        ev = _idle_events.get(sid)
        if ev is None:
            ev = threading.Event()
            _idle_events[sid] = ev
        ev.clear()
        if sid in _active_sids:
            return sid
        _active_sids.add(sid)
    try:
        from agent.memory_provider import spawn_context_thread

        thread = spawn_context_thread(
            _drain_session,
            name=f"proc-outcome-{sid[:16]}",
            args=(sid,),
            passive=True,
        )
        thread.start()
    except Exception:  # health: allow BLE001 -- best-effort trigger must never abort spawn or finish
        with _state_lock:
            _dirty.pop(sid, None)
            _clear_active_locked(sid)
        logger.warning("failed to start process outcome thread for %s", sid, exc_info=True)
    return sid


def checkpoint_and_notify(
    registry: Any,
    session: Any,
    *,
    settled_id: Optional[str] = None,
    notify: bool = True,
    trigger: str = "notice",
) -> Optional[str]:
    """Persist checkpoint state before dispatching an async outcome refresh."""
    if settled_id is None:
        registry._write_checkpoint()
    else:
        registry._write_checkpoint(settled_id=settled_id)
    return notify_process_outcome(session, trigger) if notify else None


def wait_for_pending(sid: Optional[str] = None, timeout: float = 5.0) -> bool:
    """Wait until queued process-outcome refreshes complete within a shared deadline."""
    with _state_lock:
        events = [ev for k, ev in _idle_events.items() if sid is None or k == sid]
    deadline = time.monotonic() + max(0.0, timeout)
    for ev in events:
        remaining = max(0.0, deadline - time.monotonic())
        if not ev.wait(timeout=remaining):
            return False
    return True
