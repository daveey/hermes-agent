"""Argparse -> Aurora HTTP boundary, without local board fallback."""
import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from hermes_cli import kanban, kanban_db
from hermes_cli.kanban_parser import build_parser


def _parse(argv):
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers(dest="command"))
    return parser.parse_args(["kanban", *argv])


@pytest.fixture
def quality_server(monkeypatch):
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            parts = urlsplit(self.path)
            calls.append((self.command, parts.path, parse_qs(parts.query), self.headers.get("Authorization")))
            raw = json.dumps({"since": "30d", "lanes": [{
                "lane": "hermes", "project_inbox": None, "cards_done": 2,
                "first_pass_pct": 50.0, "changes_requested": 1, "changes_requested_per_card": 0.5,
                "blocks": 1, "escalations": 0, "fixup_commits_after_approval": None,
                "fixup_cards_observed": 0, "median_time_to_review_seconds": 12.0,
                "review_cards_observed": 1,
            }]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_PATCH(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.command, self.path, body))
            raw = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    monkeypatch.setenv("HERMES_AURORA_CP_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "fixture-token")
    monkeypatch.setattr(kanban_db, "init_db", lambda *a, **kw: pytest.fail("local board opened"))
    try:
        yield calls
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_quality_argparse_client_http_and_text(quality_server, capsys):
    assert kanban.kanban_command(_parse(["stats", "--quality", "--since", "30d", "--json"])) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["lanes"][0]["first_pass_pct"] == 50.0
    assert quality_server == [("GET", "/v1/cards/quality", {"since": ["30d"]}, "Bearer fixture-token")]
    assert kanban.kanban_command(_parse(["stats", "--quality"])) == 0
    text = capsys.readouterr().out
    assert "First-pass: 50.0%" in text
    assert "fix-up commits: unknown" in text
    assert "Returns/card: 0.5" in text


def test_verdict_only_records_stated_feedback(quality_server, capsys):
    assert kanban.kanban_command(_parse(["verdict", "t_example", "changed", "--note", "Reworked the layout"])) == 0
    assert quality_server == [("PATCH", "/v1/cards/t_example", {
        "actor": "concierge-user-verdict",
        "metadata": {"user_verdict": "changed", "user_verdict_note": "Reworked the layout"},
    })]
    assert "Recorded user verdict changed" in capsys.readouterr().out
