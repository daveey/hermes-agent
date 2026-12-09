"""Role authority comes from receiving-bot configuration and transport IDs, never names.

This is a tool-policy boundary, not an OS sandbox: file/terminal capabilities are separate.
"""
from dataclasses import dataclass, replace
from functools import partial, wraps
from typing import Literal

from gateway.config import Platform
from gateway.session_identity import identity_of, receiving_bridge_home
from gateway.slash_access import _coerce_id_list, _whatsapp_principal_matcher, policy_for_runner_source


@dataclass(frozen=True)
class SenderAuthority:
    role: Literal["owner", "admin", "member"] = "member"
    platform: str = ""
    user_id: str = ""
    scope_id: str = ""
    transport_profile: str = "default"
    # Only a resolved standalone gateway can explain a NULL persisted receiving transport.
    standalone_transport: bool = False


def for_source(runner, source, *, actor_id=None) -> SenderAuthority:
    """Resolve the immutable actor against the RECEIVING profile, not a routed runtime's config."""
    uid = str(source.user_id or "") if actor_id is None else str(actor_id or "")
    identity = identity_of(source)
    transport = identity.transport_profile if identity is not None else (getattr(source, "profile", None) or "default")
    authority = SenderAuthority(platform=source.platform.value, user_id=uid,
                                scope_id=str(getattr(source, "scope_id", None) or ""), transport_profile=transport,
                                standalone_transport=identity is not None and not identity.multiplexed)
    if source.platform == Platform.LOCAL:
        return replace(authority, role="owner")
    if not uid:
        return authority
    config = getattr(runner, "config", None)
    primary = getattr(runner, "_primary_profile_name", None) or "default"
    if getattr(config, "multiplex_profiles", False) and transport != primary:
        config = (getattr(runner, "_profile_configs", None) or {}).get(transport)
    platforms = getattr(config, "platforms", None) or {}
    platform_config = platforms.get(source.platform)
    extra = getattr(platform_config, "extra", None)
    extra = extra if isinstance(extra, dict) else platform_config if isinstance(platform_config, dict) else {}
    owners = _coerce_id_list(extra.get("allow_owner_from"))
    # A phone and LID with identical digits are different principals without a bridge mapping.
    owner_matches = (_whatsapp_principal_matcher(receiving_bridge_home(source))(uid, frozenset(owners))
                     if source.platform in (Platform.WHATSAPP, Platform.WHATSAPP_CLOUD) else uid in owners)
    if owner_matches:
        return replace(authority, role="owner")
    admins = policy_for_runner_source(runner, source)
    if admins.enabled and admins.is_admin(uid):
        return replace(authority, role="admin")
    return authority


def for_event(runner, event) -> SenderAuthority:
    return for_source(runner, event.source, actor_id=event.sender_id())


def command_sender_policy(handler):
    """Off-turn /refine and /review forks inherit the invoker, not the cached agent's opener."""
    @wraps(handler)
    async def bound(runner, event, *args, **kwargs):
        from gateway.session_context import sender_authority_scope
        with sender_authority_scope(for_event(runner, event), event):
            return await handler(runner, event, *args, **kwargs)
    return bound


def turn_policy(runner, source, actor_id):
    """Bind both the opener and the queued-follow-up resolver in the turn's context."""
    return {"sender_authority": for_source(runner, source, actor_id=actor_id),
            "sender_resolver": partial(for_event, runner)}


def user_line(source, authority: SenderAuthority, *, redact_pii: bool = False) -> str:
    """A per-message (not cached-system) identity line; hostile display labels remain quoted data."""
    from gateway.session import _format_untrusted_prompt_value, _hash_sender_id, _should_redact_pii
    label = source.user_name or authority.user_id or "unknown"
    if _should_redact_pii(source.platform, redact_pii):
        label = _hash_sender_id(label)
    return f"**User:** {_format_untrusted_prompt_value(label)} (verified role: {authority.role})"


def label_turn(source, authority: SenderAuthority, text: str, *, redact_pii: bool = False) -> str:
    """Label messaging input; native/local protocol payloads remain byte-for-byte unchanged."""
    if source.platform == Platform.LOCAL:
        return text
    return f"{user_line(source, authority, redact_pii=redact_pii)}\n{text}"
