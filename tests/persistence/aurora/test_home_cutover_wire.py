"""Policy selection through the real HTTP transport; no CP/PG mutation."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from persistence import ProfileScope
from persistence.aurora import AuroraBackend
from persistence.aurora._transport import AuroraTransport
from persistence.aurora import home_cutover


@pytest.mark.parametrize("mode", ["unset", "on", "off", "missing_route", "permission_denied"])
@pytest.mark.parametrize("primary", [None, "0"])
def test_policy_wire(tmp_path, monkeypatch, mode, primary):
    monkeypatch.delenv("HERMES_AURORA_PHYSICAL_OWNER", raising=False)
    monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)
    if primary is not None:
        monkeypatch.setenv("HERMES_AURORA_PRIMARY", primary)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_CONTROL_PLANE_TOKEN", "fixture-token")
    monkeypatch.setattr(home_cutover, "hostname", lambda: "Worker-A")
    (tmp_path / "install_id").write_text("a" * 32 + "\n")
    home = tmp_path / "profiles" / "name with spaces"
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            calls.append((url.path, parse_qs(url.query), self.headers.get("Authorization")))
            status = {"missing_route": 404, "permission_denied": 403}.get(mode, 200)
            payload = {"host": "Worker-A", "profile_home": str(home),
                       "configured": mode != "unset", "physical_owner": mode == "on",
                       "revision": 0 if mode == "unset" else 1, "updated_at": None}
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    backend = AuroraBackend(transport=AuroraTransport(base_url=f"http://127.0.0.1:{server.server_port}"))
    try:
        scope = ProfileScope(home, "name with spaces")
        store = backend.open(scope)
        assert (store._owner is not None) == (primary is None or mode == "on")
        assert backend.coordination_owner(scope) == store._owner
        assert store.runtime._ctx.coordination_owner == store._owner
        assert store.admissions._ctx.coordination_owner == store._owner
        assert store._physical_readers == (mode == "on")
        assert (store.sessions._ctx.coordination_owner is not None) == (mode == "on")
        assert (store.messages._ctx.coordination_owner is not None) == (mode == "on")
        assert calls == [("/v1/hosts/Worker-A/home-cutover-policy",
                          {"profile_home": [str(home)]}, "Bearer fixture-token")]
        assert not home.exists()
        assert not (tmp_path / "state.db").exists()
    finally:
        backend.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
