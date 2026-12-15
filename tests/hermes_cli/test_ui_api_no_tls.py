"""The fixed HTTP UI hop must not load TLS trust roots on the gateway loop."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ssl
import threading

from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli.ui_api.proxy import forward_ui_request


def test_loopback_forwarding_does_not_initialize_tls(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ui child")

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    app = FastAPI()
    app.state.ui_api_port = server.server_port
    app.state.bound_host = "127.0.0.1"

    @app.middleware("http")
    async def forward(request, call_next):
        response = await forward_ui_request(request)
        return response if response is not None else await call_next(request)

    def forbidden_tls(*_args, **_kwargs):
        raise AssertionError("loopback HTTP forwarding initialized TLS")

    monkeypatch.setattr(ssl, "create_default_context", forbidden_tls)
    try:
        with TestClient(app, base_url="http://127.0.0.1") as client:
            for _ in range(3):
                response = client.get("/api/plugins/fixture")
                assert response.status_code == 200
                assert response.content == b"ui child"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive()
