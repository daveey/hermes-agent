"""Request-local app ownership for shared dashboard plugin HTTP routes.

The legacy dashboard still owns its discovery/monkeypatch seam. The stateless
listener binds its own application instead; shared helpers must not import the
legacy composition root when serving that listener.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_current_app: ContextVar[Any] = ContextVar("dashboard_http_app", default=None)


@contextmanager
def app_scope(app):
    token = _current_app.set(app)
    try:
        yield
    finally:
        _current_app.reset(token)


def dashboard_app():
    app = _current_app.get()
    if app is not None:
        return app
    from hermes_cli.web_server import app
    return app


def dashboard_plugins(force_rescan: bool = False) -> list:
    app = _current_app.get()
    if app is None:
        from hermes_cli.web_server import _get_dashboard_plugins
        return _get_dashboard_plugins(force_rescan=force_rescan)
    from hermes_cli.web_server_plugin_profiles import profile_dashboard_plugins
    from hermes_constants import get_hermes_home
    return profile_dashboard_plugins(get_hermes_home(), force_rescan=force_rescan)
