"""``aurora.connection``: the Aurora control-plane URL and bearer token for the focused profile.

The Desktop drawer renders Aurora's ``/v1/state`` snapshot and posts operator actions over its own
HTTP/SSE client; it needs the resolved connection, which ``config.get`` cannot give it (it never
resolves the token envs). Resolution honors ``HERMES_CONTROL_PLANE_*`` / ``HERMES_AURORA_CP_*`` /
``HERMES_CP_API_TOKEN`` env aliases, ``<profile_home>/aurora-cp.env``, and ``control_plane.url`` /
``control_plane.token_env`` over the profile's config and its secret scope, so a secondary profile
never sees the launch profile's env. No board, lease or IPC state is read or kept here.

Bodies are rebound onto server.py's globals (method_ctx.bind_module) and reference them bare.
"""

from __future__ import annotations

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method
_profile_scoped = _registry.profile_scoped

_AURORA_URL_ENVS = ("HERMES_CONTROL_PLANE_URL", "HERMES_AURORA_CP_URL")
_AURORA_TOKEN_ENVS = ("HERMES_CONTROL_PLANE_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_AURORA_CP_TOKEN")


def _aurora_profile_env_file() -> dict[str, str]:
    """Read ``<profile_home>/aurora-cp.env`` for the bound profile, guarding ~/.hermes under pytest."""
    from pathlib import Path
    from agent.secret_scope import load_env_file
    from hermes_cli.aurora_pytest_guard import pytest_live_aurora_blocked
    from hermes_constants import get_hermes_home_override

    home = Path(get_hermes_home_override() or _launch_home())
    env_path = home / "aurora-cp.env"
    if pytest_live_aurora_blocked():
        from hermes_state_guard import _account_hermes_root

        acct = _account_hermes_root()
        if acct is not None:
            try:
                if home.resolve() == acct or (env_path.exists() and env_path.resolve() == (acct / "aurora-cp.env")):
                    return {}
            except OSError:
                return {}
    return load_env_file(env_path)


def _aurora_configured_url(config, env, file_env) -> str:
    """Resolve the Aurora control-plane base URL (secret scope -> aurora-cp.env -> config.yaml)."""
    from collections.abc import Mapping

    for source in (env, file_env):
        for key in _AURORA_URL_ENVS:
            val = (source.get(key) or "").strip()
            if val:
                return val.rstrip("/")
    section = (config or {}).get("control_plane") if isinstance(config, Mapping) else None
    url = str(section.get("url") or "").strip() if isinstance(section, Mapping) else ""
    return url.rstrip("/")


def _aurora_configured_token(config, env, file_env):
    """Resolve the optional Aurora bearer token (secret scope -> aurora-cp.env -> token_env)."""
    from collections.abc import Mapping

    for source in (env, file_env):
        for key in _AURORA_TOKEN_ENVS:
            val = (source.get(key) or "").strip()
            if val:
                return val
    section = (config or {}).get("control_plane") if isinstance(config, Mapping) else None
    name = str(section.get("token_env") or "").strip() if isinstance(section, Mapping) else ""
    if not name:
        return None
    for source in (env, file_env):
        val = (source.get(name) or "").strip()
        if val:
            return val
    return None


@method("aurora.connection")
@_profile_scoped
def _(rid, params: dict) -> dict:
    """``{connection: {base_url, token} | null}``: null when no control-plane URL is configured.
    The token is never logged and never part of an error message."""
    try:
        from agent.secret_scope import get_secret
        from hermes_cli.config import load_config_readonly

        class _ScopedEnv:
            """``env`` for ``_aurora_configured_*``: names resolve through the bound profile secret
            scope, never the process ``os.environ`` (which is the launch profile's)."""

            def get(self, key, default=None):
                return get_secret(key, default)

        config, env, file_env = load_config_readonly(), _ScopedEnv(), _aurora_profile_env_file()
        base_url = _aurora_configured_url(config, env, file_env)
        if not base_url:
            return _ok(rid, {"connection": None})
        return _ok(rid, {"connection": {"base_url": base_url, "token": _aurora_configured_token(config, env, file_env)}})
    except (OSError, ValueError, RuntimeError) as exc:
        return _err(rid, 5091, f"aurora.connection failed: {type(exc).__name__}")


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
