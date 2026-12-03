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


@method("aurora.connection")
@_profile_scoped
def _(rid, params: dict) -> dict:
    """``{connection: {base_url, token} | null}``: null when no control-plane URL is configured.
    The token is never logged and never part of an error message."""
    try:
        from hermes_cli import control_plane
        from agent.secret_scope import get_secret
        from hermes_cli.config import load_config_readonly

        class _ScopedEnv:
            """``env`` for ``configured_*``: names resolve through the bound profile secret scope,
            never the process ``os.environ`` (which is the launch profile's)."""

            def get(self, key, default=None):
                return get_secret(key, default)

        config, env = load_config_readonly(), _ScopedEnv()
        base_url = control_plane.configured_url(config, env)
        if not base_url:
            return _ok(rid, {"connection": None})
        return _ok(rid, {"connection": {"base_url": base_url, "token": control_plane.configured_token(config, env)}})
    except (OSError, ValueError, RuntimeError) as exc:
        return _err(rid, 5091, f"aurora.connection failed: {type(exc).__name__}")


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
