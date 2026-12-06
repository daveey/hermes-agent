"""Candidate selection for resumed sessions, including Relay fronted platforms."""
import logging
from typing import Any, Optional

from gateway.config import Platform

logger = logging.getLogger("gateway.run")


def resume_pending_candidates(runner: Any, platform: Optional[Platform] = None) -> Optional[list]:
    """Snapshot pending entries unless enumeration fails or the boot loop breaker trips."""
    relay = runner._primary_adapters().get(Platform.RELAY) if platform == Platform.RELAY else None
    fronts = getattr(relay, "fronts_platform", None)
    try:
        with runner.session_store._lock:
            runner.session_store._ensure_loaded_locked()
            candidates = [
                entry for entry in runner.session_store._entries.values()
                if entry.resume_pending
                and not entry.suspended
                and entry.origin is not None
                and entry.resume_reason in runner._AUTO_RESUME_REASONS
                and (platform is None or entry.origin.platform == platform
                     or (callable(fronts) and fronts(entry.origin.platform)))
            ]
    except Exception as exc:
        logger.warning("Failed to enumerate resume-pending sessions: %s", exc, exc_info=True)
        return None
    # Only boots with interrupted sessions count; a tripped boot still serves inbound.
    if candidates:
        try:
            from gateway import restart_loop_guard as guard
            max_restarts, window, max_gap = runner._restart_loop_guard_config()
            if guard.check_and_record(max_restarts, window, max_gap_seconds=max_gap):
                return None
        except Exception as exc:
            logger.debug("Restart-loop guard check skipped: %s", exc, exc_info=True)
    return candidates


def resume_admission_held(runner: Any, entry: Any, source: Any) -> bool:
    """Only the routed runtime home may inspect a restored candidate's admission.

    The routing index can outlive its original session (including a history-waived
    cutover). It is not physical ownership evidence. Check membership before
    lineage/FIFO reads; never search other homes for an owner or adopt the row.
    """
    from gateway.profile_routing import ProfileRouteRejected
    from gateway.session_authorities import authority_for_home, holds_admission
    from gateway.session_persistence import authority_persistence
    from persistence.core.errors import AuthorityRefusal

    # Legacy bare runners have no canonical admission service.
    if (getattr(runner, 'session_authorities', None) is None
            and getattr(runner, 'session_authority', None) is None):
        return False
    try:
        home = runner._resolve_profile_home_for_source(source)
    except ProfileRouteRejected:
        return True
    authority = authority_for_home(runner, home)
    if authority is None or getattr(authority, 'retiring', False):
        return True
    try:
        owned = authority_persistence(authority).sessions.owns_session(entry.session_id)
    except AuthorityRefusal as exc:
        if exc.reason != 'owner_mismatch':
            raise
        # Only this membership refusal is expected for an old routing hint.
        # Refusals from the subsequent admission/lineage reads still propagate.
        logger.warning("Skipping auto-resume of %s: routed store does not own the session", entry.session_id)
        return True
    if not owned:
        return True
    return holds_admission(authority, entry.session_id)
