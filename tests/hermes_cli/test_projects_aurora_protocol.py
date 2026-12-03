"""An uncertain transaction outcome must never permit subsequent requests."""
import http.server
import json
import sqlite3
import threading

import pytest

from hermes_cli.project_store.aurora import Connection


@pytest.mark.parametrize("operation", ["commit", "rollback"])
@pytest.mark.parametrize("failure", ["json", "framing", "encoding", "http", "http-framing"])
def test_failed_transaction_reply_discards_connection(operation, failure):
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(self.path)
            if self.path.endswith("/begin"):
                payload = json.dumps({"tx_id": "fixture-tx"}).encode()
            elif self.path.endswith(f"/{operation}"):
                payload = b"\xff" if failure == "encoding" else b'{"ok":'
            else:
                payload = json.dumps({"results": [{"columns": ["value"], "rows": [[1]]}]}).encode()
            finishing = self.path.endswith(f"/{operation}")
            self.send_response(503 if finishing and failure.startswith("http") else 200)
            if failure in {"framing", "http-framing"} and finishing:
                self.send_header("Content-Length", str(len(payload) + 20))
            self.end_headers()
            self.wfile.write(payload)

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    conn = Connection(f"http://127.0.0.1:{server.server_port}", "fixture-only", "default")
    try:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError):
            getattr(conn, operation)()
        assert not conn.in_transaction
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            conn.execute("SELECT 1 AS value")
        conn.close()
        assert requests == [
            "/v1/stores/pg-schema/projects/tx/begin",
            f"/v1/stores/pg-schema/projects/tx/fixture-tx/{operation}",
        ]
    finally:
        conn.close()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.parametrize("operation", ["commit", "rollback"])
def test_transaction_cancellation_discards_connection(monkeypatch, operation):
    conn = Connection("http://127.0.0.1:1", "fixture-only", "default")
    conn._tx_id = "fixture-tx"

    def cancel(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(conn, "_post", cancel)
        with pytest.raises(KeyboardInterrupt):
            getattr(conn, operation)()
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        conn.execute("SELECT 1")
    conn.close()
