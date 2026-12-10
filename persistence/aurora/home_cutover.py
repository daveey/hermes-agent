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


def physical_owner_override(scope: ProfileScope) -> bool | None:
    """Resolve an explicit rollout override, distinct from an absent CP policy."""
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
    return None


def physical_owner_enabled(transport: AuroraTransport, scope: ProfileScope) -> bool:
    """Honor overrides; missing, unreadable or malformed CP policy stays OFF.

    Reader cutover is independent of runtime authority and never selects SQLite.
    """
    override = physical_owner_override(scope)
    if override is not None:
        return override

    from gateway.run_bootstrap import is_worker_isolated_home
    from hermes_constants import get_default_hermes_root

    root = get_default_hermes_root(home=scope.profile_dir)
    if (is_worker_isolated_home(scope.profile_dir) or is_worker_isolated_home(root)) and (
        (root / "install_id").is_file() or (scope.profile_dir / "install_id").is_file()
    ):
        return True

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
