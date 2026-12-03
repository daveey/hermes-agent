"""Aurora project refreshes use scoped committed revisions, not legacy file writes.

The HTTP fixture is a bounded revision endpoint oracle; PostgreSQL trigger/commit
semantics are covered by the companion control-plane integration suite.
"""
import http.server
import json
import threading

import pytest

from hermes_cli.control_plane import ControlPlaneClient
from tui_gateway import server
from tui_gateway.project_changes import project_revision


@pytest.fixture
def project_watch(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    coder = root / "profiles" / "coder"
    coder.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    for key in ("HERMES_AURORA_CP_URL", "HERMES_CONTROL_PLANE_URL",
                "HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(server, "_hermes_home", str(root))
    monkeypatch.setattr(server, "_watched_homes", lambda: [root, coder])
    monkeypatch.setattr(server, "_project_home_signals", {}, raising=False)
    monkeypatch.setattr(server, "_change_sigs", {})
    monkeypatch.setattr(server, "_change_checked_at", {})
    monkeypatch.setattr(server, "_change_broadcast_at", {})
    # Other watch families are unrelated and must not read host state.
    monkeypatch.setattr(server, "_CHANGE_WATCHES", {
        "projects.changed": (2.0, server._projects_sig, dict)})
    events = []
    monkeypatch.setattr(server, "_broadcast_global_event", lambda *args: events.append(args))
    state = {"default": 0, "coder": 0, "status": 200, "requests": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/v1/stores/pg-schema/projects/exec"
            assert body["read_only"] is True
            assert body["statements"] == [{
                "sql": "SELECT COALESCE(MAX(revision),0) FROM change_revisions", "params": []}]
            profile = body["profile"]
            assert self.headers["Authorization"] == f"Bearer {profile}-fixture"
            state["requests"].append(profile)
            self.send_response(state.get(f"{profile}_status", state["status"]))
            self.end_headers()
            self.wfile.write(json.dumps({"results": [{"rows": [[state[profile]]]}]}).encode())

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_port}"
    for home, profile in ((root, "default"), (coder, "coder")):
        (home / "aurora-cp.env").write_text(
            f"HERMES_AURORA_CP_URL={url}\nHERMES_AURORA_CP_TOKEN={profile}-fixture\n")
    try:
        yield root, coder, state, events
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()


def test_remote_revision_refreshes_once_without_sqlite_and_keeps_scope(project_watch):
    root, coder, state, events = project_watch
    server._broadcast_watched_changes(now=0)
    assert events == []
    assert state["requests"] == ["default", "coder"]
    state["coder"] = 1
    server._broadcast_watched_changes(now=2)
    assert events == [("projects.changed", {})]
    server._broadcast_watched_changes(now=4)
    assert events == [("projects.changed", {})]
    # A foreign-profile change does not contaminate the default profile's revision.
    assert server._under_home(str(root), lambda: project_revision(root))[-1] == 0
    assert server._under_home(str(coder), lambda: project_revision(coder))[-1] == 1
    assert not list(root.rglob("projects.db*"))
    (root / "projects.db").write_text("untouched legacy shadow")
    server._broadcast_watched_changes(now=6)
    assert events == [("projects.changed", {})]


@pytest.mark.parametrize("invalid", ["invalid", -1, True])
def test_failed_and_malformed_reads_retain_baseline_then_retry(project_watch, invalid):
    root, _, state, events = project_watch
    server._broadcast_watched_changes(now=0)
    baseline = server._change_sigs["projects.changed"]
    state["status"] = 503
    server._broadcast_watched_changes(now=2)
    assert server._change_sigs["projects.changed"] == baseline
    state["status"] = 200
    state["default"] = invalid
    server._broadcast_watched_changes(now=4)
    assert server._change_sigs["projects.changed"] == baseline
    state["default"] = 0
    server._broadcast_watched_changes(now=6)
    assert events == []
    state["default"] = 1
    server._broadcast_watched_changes(now=8)
    assert events == [("projects.changed", {})]
    assert not list(root.rglob("projects.db*"))


@pytest.mark.parametrize("initially_unavailable", [False, True])
def test_failed_home_does_not_block_healthy_home_or_invent_recovery_change(
    project_watch, initially_unavailable
):
    _, _, state, events = project_watch
    if initially_unavailable:
        state["coder_status"] = 503
    server._broadcast_watched_changes(now=0)
    state["coder_status"] = 503
    state["default"] = 1
    server._broadcast_watched_changes(now=2)
    assert events == [("projects.changed", {})]
    state["coder"] = 7 if initially_unavailable else 0
    server._broadcast_watched_changes(now=4)
    assert len(events) == 1
    state["coder_status"] = 200
    server._broadcast_watched_changes(now=6)
    assert len(events) == 1  # First successful read seeds, recovery alone is not a write.
    state["coder"] += 1
    server._broadcast_watched_changes(now=8)
    assert len(events) == 2


def test_failed_home_keeps_last_good_and_cache_prunes_unwatched_homes(project_watch, monkeypatch):
    root, _, state, events = project_watch
    server._broadcast_watched_changes(now=0)
    state["coder_status"] = 503
    state["coder"] = 1
    server._broadcast_watched_changes(now=2)
    assert events == []
    state["coder_status"] = 200
    server._broadcast_watched_changes(now=4)
    assert events == [("projects.changed", {})]
    monkeypatch.setattr(server, "_watched_homes", lambda: [root])
    server._broadcast_watched_changes(now=6)
    assert set(server._project_home_signals) == {str(root)}


def test_failed_aurora_home_does_not_block_sqlite_home(project_watch, monkeypatch):
    root, coder, state, events = project_watch
    monkeypatch.delenv("HERMES_AURORA_PRIMARY")
    with (coder / "aurora-cp.env").open("a") as env:
        env.write("HERMES_AURORA_PRIMARY=1\n")
    state["coder_status"] = 503
    server._broadcast_watched_changes(now=0)
    (root / "projects.db").write_text("local project write")
    server._broadcast_watched_changes(now=2)
    assert events == [("projects.changed", {})]
    assert state["requests"] == ["coder", "coder"]


def test_missing_primary_token_never_uses_sqlite_shadow(project_watch):
    root, _, state, events = project_watch
    server._broadcast_watched_changes(now=0)
    (root / "aurora-cp.env").write_text("HERMES_AURORA_CP_URL=http://127.0.0.1:1\n")
    (root / "projects.db").write_text("legacy write is not authoritative")
    state["coder"] = 1
    server._broadcast_watched_changes(now=2)
    assert events == [("projects.changed", {})]
    (root / "projects.db").write_text("another legacy write")
    server._broadcast_watched_changes(now=4)
    assert len(events) == 1


def test_revision_probe_uses_short_timeout(project_watch, monkeypatch):
    root, _, _, _ = project_watch
    timeouts = []
    original = ControlPlaneClient._open

    def observe(self, *args, **kwargs):
        timeouts.append(self.timeout)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ControlPlaneClient, "_open", observe)
    server._under_home(str(root), lambda: project_revision(root))
    assert timeouts == [0.5]
