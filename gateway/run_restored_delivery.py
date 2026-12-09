"""Candidate selection for resumed sessions, including Relay fronted platforms."""
import contextlib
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
    from gateway.session_authorities import holds_admission

    # Legacy bare runners have no canonical admission service.
    if (getattr(runner, 'session_authorities', None) is None
            and getattr(runner, 'session_authority', None) is None):
        return False
    authority = restored_session_authority(runner, entry, source)
    return authority is None or holds_admission(authority, entry.session_id)


def restored_session_authority(runner: Any, entry: Any, source: Any, *, expected=None):
    """Resolve routed physical membership before any lineage or admission read.

    ``expected`` limits per-profile recovery to its own routes without probing
    another served home's store. Only a membership owner_mismatch is ineligible;
    real storage failures and all subsequent custody refusals remain fail-closed.
    """
    from gateway.session_persistence import authority_persistence
    from persistence.core.errors import AuthorityRefusal

    authority = routed_session_authority(runner, source, expected=expected)
    if authority is None:
        return None
    try:
        owned = authority_persistence(authority).sessions.owns_session(entry.session_id)
    except AuthorityRefusal as exc:
        if exc.reason != 'owner_mismatch':
            raise
        logger.warning("Skipping restored route %s: routed store does not own the session", entry.session_id)
        return None
    return authority if owned else None


def routed_session_authority(runner: Any, source: Any, *, expected=None):
    """Resolve only the routed home. Caller MUST verify physical membership before use."""
    if source is None:
        return None
    from gateway.profile_routing import ProfileRouteRejected
    from gateway.session_authorities import authority_for_home
    from hermes_constants import get_hermes_home_override
    from hermes_scope import push_state

    try:
        # A bare historical origin means the launch home, not the secondary
        # whose pending scan happens to be running on this thread. Reset only
        # the ContextVar home override without re-parsing .env/config.yaml.
        scope = push_state(home=None) if get_hermes_home_override() is not None else contextlib.nullcontext()
        with scope:
            home = runner._resolve_profile_home_for_source(source)
    except ProfileRouteRejected:
        return None
    authority = authority_for_home(runner, home)
    if (authority is None or getattr(authority, 'retiring', False)
            or (expected is not None and authority is not expected)):
        return None
    return authority
