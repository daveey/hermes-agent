"""An uncertain transaction outcome must never permit subsequent requests."""
import http.server
import io
import json
import sqlite3
import threading
import urllib.error
from urllib.parse import parse_qs, urlsplit

import pytest
from persistence.core.errors import StoreUnavailable, PermanentStoreError

from hermes_cli.project_store.aurora import Connection


@pytest.mark.parametrize("sql", ["BEGIN IMMEDIATE", "COMMIT", "ROLLBACK"])
def test_retained_transaction_control_is_refused_without_wire_traffic(monkeypatch, sql):
    conn = Connection("http://127.0.0.1:1", "fixture-only", "default")
    calls = []
    monkeypatch.setattr(conn, "_post", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(PermanentStoreError, match="retained transactions are retired"):
        conn.execute(sql)
    assert calls == [] and not conn.in_transaction
    conn.close()


@pytest.mark.parametrize("status", [404, 401, 403, 503])
def test_display_revision_falls_back_only_when_route_absent(monkeypatch, status):
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            assert timeout == 0.5
            assert request.headers["Authorization"] == "Bearer fixture-only"
            assert json.loads(request.data)["profile"] == "coder"
            if request.full_url.endswith("/observe"):
                raise urllib.error.HTTPError(request.full_url, status, "fixture", {}, io.BytesIO(b"{}"))
            assert json.loads(request.data)["read_only"] is True
            return io.BytesIO(json.dumps({"results": [{"rows": [[7]]}]}).encode())

    monkeypatch.setattr("urllib.request.build_opener", lambda *args: Opener())
    conn = Connection("http://127.0.0.1:1", "fixture-only", "coder")
    if status == 404:
        assert conn.observed_revision() == 7
        assert len(requests) == 2
    else:
        with pytest.raises(StoreUnavailable):
            conn.observed_revision()
        assert len(requests) == 1
    assert not conn.in_transaction


@pytest.mark.parametrize("status", [200, 404, 401, 403, 503])
def test_display_snapshot_uses_typed_get_without_sql_fallback(status):
    requests = []
    expected = {"revision": 7, "projects": [], "active_id": None}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization"),
                             self.headers.get("Content-Length")))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(expected).encode())

        def do_POST(self):
            requests.append((self.path, None, None))
            self.send_error(500)

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    conn = Connection(f"http://127.0.0.1:{server.server_port}", "fixture-only", "coder")
    try:
        if status == 200:
            assert conn.display_snapshot() == expected
        else:
            with pytest.raises(StoreUnavailable):
                conn.display_snapshot()
        assert len(requests) == 1
        path, auth, length = requests[0]
        assert urlsplit(path).path == "/v1/stores/projects/snapshot"
        assert parse_qs(urlsplit(path).query) == {"profile": ["coder"], "include_archived": ["true"]}
        assert auth == "Bearer fixture-only"
        assert length is None
        assert not conn.in_transaction
        conn.close()
        with pytest.raises(PermanentStoreError, match="closed database"):
            conn.display_snapshot()
        assert len(requests) == 1
    finally:
        conn.close()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()