"""Single Desktop endpoint: UI child crash/restart never owns the gateway WS.

The in-flight gateway operation is barrier-controlled, not a live model call.
HTTP uses the real stateless child over TCP; WS uses the real gateway transport.
"""
from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import threading

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli.ui_api import proxy
from tests.waiting import wait_until

TOKEN = "split-test-session-credential"
HEADERS = {"X-Hermes-Session-Token": TOKEN}
NONCE = "0123456789abcdef"


@pytest.mark.parametrize("port,host,listener", [(0, "127.0.0.1", 9119),
    (65536, "127.0.0.1", 9119), (9119, "127.0.0.1", 9119), (9151, "0.0.0.0", 9119)])
def test_invalid_split_configuration(port, host, listener):
    with pytest.raises(ValueError, match="--ui-api-port"):
        proxy.validate_ui_api_port(port, host=host, listen_port=listener)


def test_http_forwarding_preserves_wire_data_and_refuses_credential_upgrade(monkeypatch):
    seen = []

    def upstream(request):
        seen.append(request)
        return httpx.Response(409, stream=httpx.ByteStream(b"original bytes"), headers=[
            ("x-repeat", "one"), ("x-repeat", "two"),
            ("connection", "x-private"), ("x-private", "drop"), ("content-encoding", "identity")])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(proxy.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(upstream), **kwargs))
    app = FastAPI()
    app.state.ui_api_port = 9151
    app.state.bound_host = "127.0.0.1"

    @app.middleware("http")
    async def split(request, call_next):
        forwarded = await proxy.forward_ui_request(request)
        return forwarded if forwarded is not None else await call_next(request)

    @app.get("/{path:path}")
    async def local(path):
        return {"local": path}

    client = TestClient(app, base_url="http://127.0.0.1")
    response = client.post("/api/plugins/fixture/a%2Fb?profile=work&x=&x=2", content=b"payload", headers={
        **HEADERS, "connection": "x-remove", "x-remove": "drop"})
    assert response.status_code == 409
    assert response.content == b"original bytes"
    assert response.headers.get_list("x-repeat") == ["one", "two"]
    assert "x-private" not in response.headers
    assert len(seen) == 1
    request = seen[0]
    assert request.url.raw_path == b"/api/plugins/fixture/a%2Fb?profile=work&x=&x=2"
    assert request.url.host == "127.0.0.1" and request.url.port == 9151
    assert request.content == b"payload"
    assert request.headers["x-hermes-session-token"] == TOKEN
    assert "x-remove" not in request.headers
    # Mutations may commit before their response is lost. Never replay them.
    def lost_ack(request):
        seen.append(request)
        raise httpx.ReadError("committed then disconnected", request=request)

    monkeypatch.setattr(proxy.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(lost_ack), **kwargs))
    assert client.post("/api/profiles/work", content=b"mutation", headers=HEADERS).status_code == 503
    assert len(seen) == 2
    assert client.get("/api/profiles", headers={**HEADERS, "Host": "foreign.example"}).status_code == 400
    assert client.get("/api/profiles", headers={**HEADERS, "X-Hermes-Gateway-Ticket": "foreign"}).status_code == 401
    assert len(seen) == 2
    for path in ("/api/profiles-other", "/api/plugins-other/", "/api/sessions", "/api/ssh/ownership"):
        assert client.get(path).json() == {"local": path.removeprefix("/")}
    assert len(seen) == 2
    proxy.validate_ui_api_port(None, host="0.0.0.0", listen_port=9119)
    proxy.validate_ui_api_port(9151, host="127.0.0.1", listen_port=9119)


class UIChild:
    """Keep the real listening socket reserved across child replacement (no port race)."""

    def __init__(self, home, log):
        self.home, self.log = home, log
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        self.proc = None

    def start(self):
        code = (
            "import socket,sys,uvicorn; from hermes_cli.ui_api.server import create_app; "
            "sock=socket.socket(fileno=int(sys.argv[1])); "
            "uvicorn.Server(uvicorn.Config(create_app(), log_level='warning', "
            "proxy_headers=False, timeout_graceful_shutdown=1)).run(sockets=[sock])")
        env = {**os.environ, "HERMES_HOME": str(self.home), "HOME": str(self.home.parent),
               "HERMES_DASHBOARD_SESSION_TOKEN": TOKEN, "HERMES_DISABLE_LAZY_INSTALLS": "1"}
        self.proc = subprocess.Popen([sys.executable, "-c", code, str(self.sock.fileno())],
            pass_fds=(self.sock.fileno(),), env=env, stdout=self.log, stderr=subprocess.STDOUT)
        wait_until(self.healthy, timeout=20, what="UI child health")

    def healthy(self):
        assert self.proc.poll() is None, "UI child exited before health"
        try:
            return httpx.get(f"http://127.0.0.1:{self.port}/healthz", timeout=0.1,
                             trust_env=False).status_code == 200
        except httpx.HTTPError:
            return False

    def stop(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait(timeout=5)
            self.proc = None

    def close(self):
        self.stop()
        self.sock.close()


@pytest.mark.platforms("posix")
def test_ui_process_replacement_keeps_inflight_gateway_ws_and_ownership(tmp_path, monkeypatch):
    from hermes_cli import web_server
    from hermes_cli.config import atomic_config_write
    from tui_gateway import server

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    atomic_config_write(home / "config.yaml", {"plugins": {"enabled": ["split-fixture"]}})
    plugin = home / "plugins" / "split-fixture" / "dashboard"
    plugin.mkdir(parents=True)
    (plugin / "manifest.json").write_text('{"name":"split-fixture","api":"plugin_api.py"}')
    (plugin / "plugin_api.py").write_text(
        "import os\nfrom fastapi import APIRouter\nrouter=APIRouter()\n"
        "@router.get('/pid')\ndef pid(): return {'pid':os.getpid()}\n")
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", TOKEN)
    monkeypatch.setattr(web_server, "_SSH_OWNER_NONCE", NONCE)
    monkeypatch.setattr(web_server, "_DASHBOARD_EMBEDDED_CHAT_ENABLED", True)
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(web_server.app.state, "bound_host", "127.0.0.1", raising=False)
    monkeypatch.setattr(web_server.app.state, "session_authority", None, raising=False)
    real_client = httpx.AsyncClient

    def bounded_client(**kwargs):
        return real_client(**{**kwargs, "timeout": 2})

    monkeypatch.setattr(proxy.httpx, "AsyncClient", bounded_client)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = server.dispatch

    def dispatch(req, transport):
        if req.get("method") != "split.inflight":
            return original(req, transport)
        started.set()
        try:
            assert release.wait(30), "test never released the in-flight operation"
            return {"jsonrpc": "2.0", "id": req["id"], "result": {"completed": True}}
        finally:
            finished.set()

    monkeypatch.setattr(server, "dispatch", dispatch)
    client = TestClient(web_server.app, base_url="http://127.0.0.1")
    with (tmp_path / "ui-child.log").open("wb") as log:
        ui = UIChild(home, log)
        monkeypatch.setattr(web_server.app.state, "ui_api_port", ui.port, raising=False)
        try:
            ui.start()
            assert client.get("/api/profiles").status_code == 401
            pid = client.get("/api/plugins/split-fixture/pid", headers=HEADERS).json()["pid"]
            assert pid == ui.proc.pid and pid != os.getpid()
            assert client.get("/api/profiles", headers=HEADERS).status_code == 200
            ownership = client.get("/api/ssh/ownership", headers=HEADERS).json()
            assert ownership["sshOwnerNonce"] == NONCE and ownership["ok"] is True
            with client.websocket_connect(f"/api/ws?token={TOKEN}", headers={"Host": "127.0.0.1"}) as ws:
                assert ws.receive_json()["params"]["type"] == "gateway.ready"
                ws.send_json({"jsonrpc": "2.0", "id": 70, "method": "split.inflight", "params": {}})
                assert started.wait(10)
                ui.stop()
                # The parent reserves the port but no child accepts HTTP while down.
                assert client.get("/api/profiles", headers=HEADERS).status_code == 503
                assert client.get("/api/ssh/ownership", headers=HEADERS).json() == ownership
                assert not finished.is_set()
                ui.start()
                new_pid = client.get("/api/plugins/split-fixture/pid", headers=HEADERS).json()["pid"]
                assert new_pid == ui.proc.pid and new_pid != pid
                assert client.get("/api/profiles", headers=HEADERS).status_code == 200
                assert client.get("/api/ssh/ownership", headers=HEADERS).json() == ownership
                release.set()
                reply = ws.receive_json()
                while reply.get("id") != 70:
                    reply = ws.receive_json()
                assert reply["result"] == {"completed": True}
                assert finished.wait(10)
        finally:
            release.set()
            ui.close()
