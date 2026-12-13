"""Small listener assembly, deliberately separate from web_server.app/lifespan.

Only HTTP UI routes are installed. In particular there is no chat, PTY,
gateway runner, cron ticker, MCP discovery, agent registry or restart drain.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.gzip import GZipMiddleware

from hermes_cli.observability.http_metrics import HTTPMetricsMiddleware
from hermes_cli.ui_api.runtime import app_scope
from hermes_cli.ui_api.proxy import is_ui_path
from hermes_cli.web_server_boundary import _is_accepted_host, should_require_auth
from hermes_cli.web_server_session_token import resolve_session_token


class UIHttpRoutes:
    """Load route definitions on first authenticated request, not on listener boot.

    Health means the listener can accept requests, not that Aurora or an optional
    plugin is available. Backend failures keep their existing HTTP status codes.
    """

    def __init__(self, app: FastAPI):
        self.app = app
        self.ready = False
        self.lock = asyncio.Lock()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        path = scope["path"]
        if not is_ui_path(path):
            await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            return
        with app_scope(self.app):
            async with self.lock:
                if not self.ready:
                    await asyncio.to_thread(self._install)
                    self.ready = True
            await self.app.router(scope, receive, send)

    def _install(self):
        from hermes_cli.web_routers import profiles
        from hermes_cli.web_server_dashboard import _register_plugin_api_fallback
        self.app.include_router(profiles.sessions_router)
        self.app.include_router(profiles.router)
        _register_plugin_api_fallback(self.app)
        # The lazy dispatcher must remain last; otherwise it recursively matches
        # the request it is handing to the freshly installed route table.
        lazy = self.app.state.ui_routes
        self.app.router.routes[:] = [r for r in self.app.router.routes if r.endpoint is not lazy]


def create_app(*, host: str = "127.0.0.1", session_token: str | None = None) -> FastAPI:
    """Create a private listener using the dashboard's existing session credential.

    This phase is loopback-only: native tickets are owned by the gateway process,
    and exposing a second cookie/native-ticket issuer would split authority.
    """
    if should_require_auth(host):
        raise ValueError("hermes-ui-api requires a loopback bind; use an authenticated local proxy")

    @asynccontextmanager
    async def lifespan(app):
        yield
        # This service owns no turn work and must never enter a gateway drain.

    app = FastAPI(title="Hermes UI API", docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    app.state.bound_host = host
    app.state.auth_required = False
    app.state.ui_session_token = session_token if session_token is not None else resolve_session_token()
    if not app.state.ui_session_token:
        raise ValueError("A nonempty dashboard session token is required")

    @app.get("/healthz")
    async def health():
        return {"ok": True, "service": "hermes-ui-api"}

    @app.middleware("http")
    async def private_boundary(request: Request, call_next):
        from hermes_cli.ui_api.auth import has_session_token
        if not _is_accepted_host(request.headers.get("host", ""), host):
            return JSONResponse({"detail": "Invalid Host header"}, status_code=400)
        if request.url.path == "/healthz":
            return await call_next(request)
        # An unrelated native ticket must not fall back to a bearer credential.
        if "x-hermes-gateway-ticket" in request.headers or not has_session_token(request):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        with app_scope(app):
            if request.url.path.startswith("/api/plugins/"):
                from hermes_cli.web_server_dashboard import _plugin_api_name, _plugin_api_request_refused
                from hermes_cli.web_server_plugin_profiles import async_plugin_request_scope, forward_secondary_plugin_request
                async with async_plugin_request_scope(request.scope):
                    name = _plugin_api_name(request.scope)
                    if await _plugin_api_request_refused(name):
                        return JSONResponse({"detail": "Plugin not found"}, status_code=404)
                    response = await forward_secondary_plugin_request(request, name)
                    if response is not None:
                        return response
            return await call_next(request)

    from hermes_cli.web_routers.http_metrics import router as metrics_router
    app.include_router(metrics_router)
    app.add_middleware(HTTPMetricsMiddleware)

    lazy = UIHttpRoutes(app)
    app.state.ui_routes = lazy
    app.router.add_route("/{path:path}", lazy,
                         methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
    return app
