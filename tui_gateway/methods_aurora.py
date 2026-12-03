"""``aurora.connection``: the Aurora control-plane URL and bearer token for the focused profile.

The Desktop drawer renders Aurora's ``/v1/state`` snapshot and posts operator actions over its own
HTTP/SSE client; it needs the resolved connection, which ``config.get`` cannot give it (it never
resolves the token envs). Resolution is ``hermes_cli.control_plane.configured_url`` /
``configured_token`` over the profile's config and its secret scope, so a secondary profile never
sees the launch profile's env. No board, lease or IPC state is read or kept here.

Bodies are rebound onto server.py's globals (method_ctx.bind_module) and reference them bare.
"""

from __future__ import annotations

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method
_profile_scoped = _registry.profile_scoped

_AURORA_PUBLIC_URL_ENVS = (
    "HERMES_AURORA_PUBLIC_URL",  # health: allow HX002 -- public Aurora URL advertised to remote SSH Desktop clients
    "HERMES_CONTROL_PLANE_PUBLIC_URL",  # health: allow HX002 -- public control-plane URL alias for remote clients
)


def _real_account_hermes_root():
    """Return the real OS user's ``~/.hermes`` (ignoring ``Path.home`` monkeypatches in tests)."""
    from pathlib import Path
    import os

    try:
        import pwd

        return (Path(pwd.getpwuid(os.getuid()).pw_dir) / ".hermes").resolve()
    except (ImportError, KeyError, OSError):
        return None


def _aurora_profile_env_file() -> dict[str, str]:
    """Read ``<profile_home>/aurora-cp.env`` for the bound profile, guarding real ``~/.hermes`` under pytest."""
    from pathlib import Path
    from agent.secret_scope import load_env_file
    from hermes_cli.aurora_pytest_guard import pytest_live_aurora_blocked
    from hermes_constants import get_hermes_home_override

    home = Path(get_hermes_home_override() or _launch_home())
    env_path = home / "aurora-cp.env"
    if pytest_live_aurora_blocked():
        acct = _real_account_hermes_root()
        if acct is not None:
            try:
                if home.resolve() == acct or (env_path.exists() and env_path.resolve() == (acct / "aurora-cp.env")):
                    return {}
            except OSError:
                return {}
    return load_env_file(env_path)


def _aurora_public_url(config, env, file_env) -> str:
    """Resolve an explicit public Aurora URL for remote SSH Desktop clients, or ``""``."""
    from collections.abc import Mapping

    for source in (env, file_env):
        for key in _AURORA_PUBLIC_URL_ENVS:
            val = (source.get(key) or "").strip()
            if val:
                return val.rstrip("/")
    section = (config or {}).get("control_plane") if isinstance(config, Mapping) else None
    public_url = str(section.get("public_url") or "").strip() if isinstance(section, Mapping) else ""
    return public_url.rstrip("/")


@method("aurora.connection")
@_profile_scoped
def _(rid, params: dict) -> dict:
    """``{connection: {base_url, token} | null}``: null when no control-plane URL is configured.
    The token is never logged and never part of an error message."""
    try:
        from hermes_cli import control_plane
        from agent.secret_scope import get_secret
        from hermes_cli.config import load_config_readonly

        file_env = _aurora_profile_env_file()

        class _ScopedEnv:
            """``env`` for ``configured_*``: names resolve through the bound profile secret scope
            and its ``aurora-cp.env``, never the launch profile's process ``os.environ``."""

            def get(self, key, default=None):
                val = get_secret(key, None)
                if val is not None and str(val).strip():
                    return val
                file_val = file_env.get(key)
                if file_val is not None and str(file_val).strip():
                    return file_val
                return default

        config, env = load_config_readonly(), _ScopedEnv()
        base_url = _aurora_public_url(config, env, file_env) or control_plane.configured_url(config, env)
        if not base_url:
            return _ok(rid, {"connection": None})
        return _ok(rid, {"connection": {"base_url": base_url, "token": control_plane.configured_token(config, env)}})
    except (OSError, ValueError, RuntimeError) as exc:
        return _err(rid, 5091, f"aurora.connection failed: {type(exc).__name__}")


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
