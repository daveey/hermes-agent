"""Load-time diagnostics for shared messaging approval authority."""

import logging

from gateway.platforms._shared import platform_gate_env
from gateway.slash_access import _coerce_id_list
from utils import is_truthy_value

logger = logging.getLogger("gateway.config")


def warn_shared_approvers(config) -> None:
    """Warn about wildcard answerers, without logging sender IDs or credentials."""
    enabled = [(p, c) for p, c in config.platforms.items() if c.enabled]
    if not enabled:
        return
    from approval.context import _get_approval_config
    from gateway.platform_env import authz_field
    from gateway.platform_registry import platform_registry

    approvals = _get_approval_config()
    if "*" not in _coerce_id_list(approvals.get("approvers", ["*"])):
        return
    for platform, platform_config in enabled:
        extra = platform_config.extra
        entry = platform_registry.get(platform.value)
        env_keys = ["GATEWAY_ALLOWED_USERS", f"{platform.value.upper()}_GROUP_ALLOWED_USERS"]
        user_env = authz_field(platform.value, "allowed_users_env", entry)
        if user_env:
            env_keys.append(user_env)
        users = set().union(*(_coerce_id_list(extra.get(k)) for k in ("allow_from", "group_allow_from", "allowed_users")))
        users.update(uid for key in env_keys for uid in _coerce_id_list(platform_gate_env(key)))
        allow_all_env = authz_field(platform.value, "allow_all_env", entry)
        open_access = any(is_truthy_value(value) for value in (
            extra.get("allow_all_users"), platform_gate_env("GATEWAY_ALLOW_ALL_USERS"),
            platform_gate_env(allow_all_env) if allow_all_env else ""))
        shared_scope = any(extra.get(k) for k in ("allowed_roles", "allowed_channels", "group_allowed_chats"))
        if open_access or shared_scope or "*" in users or len(users) > 1:
            logger.warning(
                "Shared %s gateway admits multiple users with approvals.approvers=['*']; "
                "admitted members may answer exec approvals. Configure approvals.approvers: [] "
                "and approvals.approvers_only: true, with explicit admins in each chat scope.",
                platform.value,
            )
