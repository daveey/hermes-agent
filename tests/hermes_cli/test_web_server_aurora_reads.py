"""Direct CP reads use dashboard auth and never require gateway RPC."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from hermes_cli import web_server as web
from hermes_cli.control_plane import ControlPlaneError


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(web, "_SESSION_TOKEN", "dashboard-test-token")
    monkeypatch.setattr(web.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(web.app.state, "bound_host", "127.0.0.1", raising=False)
    monkeypatch.setattr(web.app.state, "trusted_public_hosts", (), raising=False)
    monkeypatch.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "work")
    return TestClient(web.app, base_url="http://127.0.0.1", headers={web._SESSION_HEADER_NAME: "dashboard-test-token"})


@pytest.fixture
def upstream(monkeypatch):
    calls = []
    payload = {"view": "display", "messages": [{"id": 7, "content": "retained"}], "has_more": True}

    class Client:
        def __init__(self, *, timeout):
            assert timeout == 10.0

        def request(self, method, path, *, query):
            calls.append((method, path, query))
            return payload

    monkeypatch.setattr(web, "ControlPlaneClient", Client)
    return calls, payload


@pytest.mark.parametrize("path", ["", "/chat", "/chat/messages"])
def test_auth_before_cp(client, upstream, path):
    calls, _ = upstream
    response = client.get("/api/aurora/sessions" + path, headers={web._SESSION_HEADER_NAME: "wrong"})
    assert response.status_code == 401
    assert not calls


def test_display_forwarding(client, upstream):
    calls, payload = upstream
    response = client.get("/api/aurora/sessions/a%3Fb/messages", params={
        "profile_name": "other", "limit": 3, "offset": 2, "order": "oldest", "after_id": 7,
        "view": "raw", "include_ancestors": "false", "token": "untrusted",
    })
    assert response.status_code == 200
    assert response.json() == payload
    assert response.headers["cache-control"] == "no-store"
    assert calls == [("GET", "/v1/sessions/a%3Fb/messages", {
        "profile_name": "other", "view": "display", "channel": "all", "include_ancestors": "true",
        "limit": 3, "offset": 2, "order": "oldest", "after_id": 7,
    })]


def test_list_and_detail(client, upstream):
    calls, _ = upstream
    assert client.get("/api/aurora/sessions?limit=5&include_children=true").status_code == 200
    assert calls[0][1] == "/v1/sessions"
    assert calls[0][2]["profile_name"] == "work"
    assert calls[0][2]["include_children"] == "true"
    assert calls[0][2]["limit"] == 5
    assert client.get("/api/aurora/sessions/chat").status_code == 200
    assert calls[1] == ("GET", "/v1/sessions/chat", {"profile_name": "work"})


@pytest.mark.parametrize("min_messages", [0, 2])
def test_list_filters_preserve_upstream_pages_and_totals(client, upstream, min_messages):
    calls, payload = upstream
    params = {
        "profile_name": "other", "limit": 1, "min_messages": min_messages,
        "sources": "desktop,cli", "exclude_sources": "cron,subagent",
        "source": "desktop", "title": "retained", "archived": "include", "order": "created",
        "include_children": "true", "include_subagents": "true", "include_hidden": "true",
    }
    payload.clear()
    for offset, rows, has_more in ((0, [{"id": "first"}], True), (1, [{"id": "second"}], False), (2, [], False)):
        payload.update({
            "sessions": rows, "total": 2, "profile_totals": {"other": 2},
            "offset": offset, "limit": 1, "has_more": has_more,
        })
        response = client.get("/api/aurora/sessions", params={**params, "offset": offset})
        assert response.status_code == 200
        assert response.json() == payload
        assert response.headers["cache-control"] == "no-store"
        assert calls[-1] == ("GET", "/v1/sessions", {**params, "offset": offset})


@pytest.mark.parametrize("suffix,query", [
    (suffix, query)
    for suffix in ("", "/chat/messages")
    for query in ("limit=0", "limit=501", "offset=-1", "order=bad")
] + [("", "min_messages=-1"), ("", "min_messages=invalid")])
def test_bounds_before_cp(client, upstream, suffix, query):
    assert client.get(f"/api/aurora/sessions{suffix}?{query}").status_code == 422
    assert not upstream[0]


@pytest.mark.parametrize("status,expected", [(None, 503), (401, 503), (403, 403), (404, 404), (500, 503)])
def test_cp_errors_sanitized(client, monkeypatch, status, expected):
    def fail(*args, **kwargs):
        raise ControlPlaneError("secret upstream body", status=status)
    monkeypatch.setattr(web, "ControlPlaneClient", fail)
    response = client.get("/api/aurora/sessions")
    assert response.status_code == expected
    assert "secret" not in response.text


@pytest.mark.parametrize("payload", [[], {"messages": []}, {"view": "raw"}])
def test_fail_closed_on_old_or_invalid_cp(client, upstream, monkeypatch, payload):
    monkeypatch.setattr(web.ControlPlaneClient, "request", lambda *a, **k: payload)
    assert client.get("/api/aurora/sessions/chat/messages").status_code == 502


@pytest.mark.parametrize("suffix", ["", "/chat", "/chat/messages"])
def test_native_ticket_profile_and_credentials(client, monkeypatch, tmp_path, suffix):
    from hermes_cli.dashboard_auth import native_http
    home = tmp_path / "profiles" / "work"
    home.mkdir(parents=True)
    (home / "aurora-cp.env").write_text("HERMES_CONTROL_PLANE_TOKEN=work-token\n")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_TOKEN", "launch-token")
    async def admit(request):
        request.state.native_http_principal = {"profile_id": str(home)}
    monkeypatch.setattr(native_http, "authenticate_native_http", admit)
    calls = []
    class Client:
        def __init__(self, *, timeout, env):
            assert env == {"HERMES_CONTROL_PLANE_TOKEN": "work-token"}
        def request(self, method, path, *, query):
            calls.append(query)
            return {"view": "display"}
    monkeypatch.setattr(web, "ControlPlaneClient", Client)
    path = "/api/aurora/sessions" + suffix
    for query in ("profile_name=other", "profile_name=other&profile_name=work", "profile_name="):
        assert client.get(path + "?" + query).status_code == 403
    assert calls == []
    assert client.get(path).status_code == 200
    assert len(calls) == 1
    assert calls[0]["profile_name"] == "work"


def test_real_http_transport_without_gateway(client, monkeypatch):
    from hermes_cli.control_plane import ControlPlaneClient
    from urllib.parse import parse_qs, urlsplit
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append((self.path, self.headers.get("Authorization")))
            body = json.dumps({"view": "display", "messages": [], "has_more": False}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(web, "ControlPlaneClient", lambda **kw: ControlPlaneClient(
        f"http://127.0.0.1:{server.server_port}", token="cp-only-token", **kw))
    def no_gateway(*args, **kwargs):
        pytest.fail("direct read attempted gateway.sock")
    monkeypatch.setattr("hermes_cli.web_server_gateway._probe_gateway_health", no_gateway)
    import socket
    connect = socket.socket.connect
    def guarded_connect(sock, address):
        if sock.family == socket.AF_UNIX:
            no_gateway()
        return connect(sock, address)
    monkeypatch.setattr("socket.socket.connect", guarded_connect)
    try:
        filters = {"min_messages": "2", "sources": "desktop,cli", "exclude_sources": "cron,subagent"}
        response = client.get("/api/aurora/sessions", params={**filters, "limit": 2, "offset": 4})
        assert response.status_code == 200
        path, auth = received.pop()
        assert auth == "Bearer cp-only-token"
        assert urlsplit(path).path == "/v1/sessions"
        query = parse_qs(urlsplit(path).query)
        assert {key: query.get(key) for key in filters} == {key: [value] for key, value in filters.items()}
        assert query["limit"] == ["2"]
        assert query["offset"] == ["4"]
        assert query["profile_name"] == ["work"]
        response = client.get("/api/aurora/sessions/chat/messages?limit=2")
        assert response.status_code == 200
        path, auth = received.pop()
        assert auth == "Bearer cp-only-token"
        assert urlsplit(path).path == "/v1/sessions/chat/messages"
        assert parse_qs(urlsplit(path).query)["view"] == ["display"]
        assert parse_qs(urlsplit(path).query)["limit"] == ["2"]
        assert "cp-only-token" not in response.text
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
