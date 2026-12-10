"""Fail-safe physical-owner selection from the exact host/home CP policy."""
from __future__ import annotations

import logging
import os

from hermes_platform.host.facts import hostname

from ..core.context import ProfileScope
from ..core.errors import PersistenceError
from ._transport import AuroraTransport, quote

logger = logging.getLogger(__name__)
_ENABLED = frozenset({"1", "true", "yes", "on"})


def physical_owner_enabled(transport: AuroraTransport, scope: ProfileScope) -> bool:
    """Honor explicit rollout overrides; otherwise only a valid CP opt-in enables.

    Missing policy/route, unreadable policy and malformed responses stay OFF.
    This selects remote label assembly, never a local SQLite fallback. Bootstrap
    readiness is independent and cannot authorize cutover.
    """
    from hermes_cli import aurora_env
    from hermes_constants import get_default_hermes_root

    raw = os.environ.get("HERMES_AURORA_PHYSICAL_OWNER")  # health: allow HX002 -- retained emergency rollout override; normal selection is CP policy
    if raw is None or not raw.strip():
        raw = aurora_env.first_nonempty(
            ("HERMES_AURORA_PHYSICAL_OWNER",),
            aurora_env.load_profile_aurora_env(scope.profile_dir),
            aurora_env.load_profile_aurora_env(get_default_hermes_root(home=scope.profile_dir)),
        )
    if raw and raw.strip():
        return raw.strip().lower() in _ENABLED

    host = hostname()
    home = str(scope.profile_dir.resolve())
    try:
        policy = transport.request("GET", f"/v1/hosts/{quote(host)}/home-cutover-policy",
                                   query={"profile_home": home})
    except PersistenceError as exc:
        logger.warning("Physical-owner policy unavailable; keeping cutover OFF: %s", exc)
        return False
    return (
        isinstance(policy, dict)
        and policy.get("host") == host
        and policy.get("profile_home") == home
        and policy.get("configured") is True
        and policy.get("physical_owner") is True
        and type(policy.get("revision")) is int
        and policy["revision"] >= 1
    )
