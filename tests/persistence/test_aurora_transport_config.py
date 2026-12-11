"""A supervised gateway can have CP configuration only in its profile env file."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from persistence.aurora._transport import AuroraTransport


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("timeout", [None, 0, 2])
def test_profile_file_transport_reaches_authenticated_peer(tmp_path, monkeypatch, override, timeout):
    from hermes_cli import aurora_env

    home = tmp_path / "profile"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for key in (*aurora_env.URL_ENV_KEYS, *aurora_env.TOKEN_ENV_KEYS):
        monkeypatch.delenv(key, raising=False)
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            body = json.dumps({"source": "profile-peer"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as peer:
        url = f"http://127.0.0.1:{peer.server_port}"
        (home / "aurora-cp.env").write_text(
            f"HERMES_AURORA_CP_URL={url}\nHERMES_CP_API_TOKEN=file-token\n"
        )
        if override:
            monkeypatch.setenv("HERMES_AURORA_CP_URL", url)
            monkeypatch.setenv("HERMES_CP_API_TOKEN", "environment-token")
        thread = threading.Thread(target=peer.serve_forever, daemon=True)
        thread.start()
        transport = AuroraTransport(timeout=timeout)
        try:
            assert transport.request("GET", "/v1/sessions") == {"source": "profile-peer"}
            assert transport._get_client().timeout == (timeout or 15.0)
            expected = "environment-token" if override else "file-token"
            assert seen == [("/v1/sessions", f"Bearer {expected}")]
            assert transport.base_url == url
        finally:
            transport.close()
            peer.shutdown()
            thread.join(timeout=3)
        assert not thread.is_alive()
