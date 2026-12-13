"""A vanished upload is a closed client, not an ASGI middleware failure."""
import asyncio

import httpx
from fastapi import FastAPI

from hermes_cli.ui_api import proxy


def test_disconnected_upload_closes_upstream_without_retry(monkeypatch):
    clients = []
    chunks = []
    attempts = []

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            attempts.append(request)
            assert isinstance(request.stream, httpx.AsyncByteStream)
            async for chunk in request.stream:
                chunks.append(chunk)
            raise AssertionError("disconnected upload must not complete")

    real_client = httpx.AsyncClient

    def client(**kwargs):
        instance = real_client(transport=Transport(), **kwargs)
        clients.append(instance)
        return instance

    monkeypatch.setattr(proxy.httpx, "AsyncClient", client)
    app = FastAPI()
    app.state.ui_api_port = 9151
    app.state.bound_host = "127.0.0.1"

    @app.middleware("http")
    async def forward(request, call_next):
        return await proxy.forward_ui_request(request)

    async def exercise():
        incoming = iter([
            {"type": "http.request", "body": b"partial", "more_body": True},
            {"type": "http.disconnect"},
        ])
        sent = []

        async def receive():
            return next(incoming, {"type": "http.disconnect"})

        async def send(message):
            sent.append(message)

        await app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                   "method": "POST", "scheme": "http", "path": "/api/plugins/session-panel/changes",
                   "raw_path": b"/api/plugins/session-panel/changes", "query_string": b"",
                   "headers": [(b"host", b"127.0.0.1")], "server": ("127.0.0.1", 9119),
                   "client": ("127.0.0.1", 1234)}, receive, send)
        assert sent[0]["status"] == 499

    asyncio.run(exercise())
    assert len(attempts) == 1
    assert chunks == [b"partial"]
    assert len(clients) == 1 and clients[0].is_closed
