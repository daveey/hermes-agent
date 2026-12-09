"""Aurora sessions.changed broadcasts track Aurora CP's /v1/state/cursor, not local SQLite."""
from __future__ import annotations

import http.server
import json
import threading

import pytest

from tui_gateway import server


@pytest.fixture
def sessions_watch(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    coder = root / "profiles" / "coder"
    coder.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    for key in (
        "HERMES_AURORA_CP_URL",
        "HERMES_CONTROL_PLANE_URL",
        "HERMES_AURORA_CP_TOKEN",
        "HERMES_CP_API_TOKEN",
        "HERMES_CONTROL_PLANE_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(server, "_hermes_home", str(root))
    monkeypatch.setattr(server, "_watched_homes", lambda: (root, coder))
    monkeypatch.setattr(server, "_session_home_signals", {}, raising=False)
    monkeypatch.setattr(server, "_aurora_cursor_cache", {}, raising=False)
    monkeypatch.setattr(server, "_AURORA_SESSIONS_POLL_S", 0.0, raising=False)
    monkeypatch.setattr(server, "_change_sigs", {})
    monkeypatch.setattr(server, "_change_checked_at", {})
    monkeypatch.setattr(server, "_change_broadcast_at", {})
    monkeypatch.setattr(
        server,
        "_CHANGE_WATCHES",
        {"sessions.changed": (0.5, server._sessions_sig, dict)},
    )
    events = []
    monkeypatch.setattr(server, "_broadcast_global_event", lambda *args: events.append(args))
    state = {"cursor": 10, "status": 200, "requests": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            assert self.path == "/v1/state/cursor"
            assert self.headers["Authorization"] == "Bearer shared-hub-token"
            state["requests"] += 1
            self.send_response(state["status"])
            self.end_headers()
            self.wfile.write(json.dumps({"cursor": state["cursor"]}).encode())

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_port}"
    (root / "aurora-cp.env").write_text(
        f"HERMES_AURORA_CP_URL={url}\nHERMES_AURORA_CP_TOKEN=shared-hub-token\n"
    )
    try:
        yield root, coder, state, events
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()


def test_aurora_cursor_fires_sessions_changed_and_deduplicates_profiles(sessions_watch):
    root, _, state, events = sessions_watch
    server._broadcast_watched_changes(now=0.0)
    assert events == []
    # Two served profiles sharing the same Aurora CP target make only 1 HTTP request per pass.
    assert state["requests"] == 1

    state["cursor"] = 11
    server._broadcast_watched_changes(now=2.5)
    assert events == [("sessions.changed", {})]
    assert state["requests"] == 2

    # Unchanged cursor does not re-broadcast.
    server._broadcast_watched_changes(now=5.0)
    assert events == [("sessions.changed", {})]
    assert state["requests"] == 3

    # Untouched legacy state.db stub does not interfere or trigger SQLite fallback.
    assert not list(root.rglob("state.db*"))


@pytest.mark.parametrize("invalid", ["invalid", -1, True, None])
def test_failed_and_malformed_cursor_reads_retain_baseline(sessions_watch, invalid):
    _, _, state, events = sessions_watch
    server._broadcast_watched_changes(now=0.0)
    baseline = server._change_sigs["sessions.changed"]

    state["status"] = 503
    server._broadcast_watched_changes(now=2.5)
    assert server._change_sigs["sessions.changed"] == baseline
    assert events == []

    state["status"] = 200
    state["cursor"] = invalid
    server._broadcast_watched_changes(now=5.0)
    assert server._change_sigs["sessions.changed"] == baseline
    assert events == []

    # Recovery to the same cursor does not invent a false change.
    state["cursor"] = 10
    server._broadcast_watched_changes(now=7.5)
    assert events == []

    # Real advance after recovery fires once.
    state["cursor"] = 12
    server._broadcast_watched_changes(now=10.0)
    assert events == [("sessions.changed", {})]


def test_disconnected_session_projection_does_not_poll_and_catches_up(sessions_watch):
    _, _, state, events = sessions_watch
    server._broadcast_watched_changes(now=0.0)
    assert state["requests"] == 1
    state["cursor"] = 11
    for tick in range(1, 21):
        server._broadcast_watched_changes(now=float(tick), client_connected=False)
    assert state["requests"] == 1
    assert events == []
    server._broadcast_watched_changes(now=21.0, client_connected=True)
    assert state["requests"] == 2
    assert events == [("sessions.changed", {})]


def test_disconnected_projection_preserves_internal_room_observation(monkeypatch):
    reads = []
    monkeypatch.setattr(server, "_change_sigs", {})
    monkeypatch.setattr(server, "_change_checked_at", {})
    monkeypatch.setattr(server, "_CHANGE_WATCHES", {
        event: (0.5, lambda event=event: reads.append(event), dict)
        for event in ("sessions.changed", "projects.changed", "platforms.changed", "groups.changed")
    })
    server._broadcast_watched_changes(now=1.0, client_connected=False)
    assert reads == ["groups.changed"]


@pytest.mark.parametrize("stdio,peers,expected", [
    (False, set(), 0), (True, set(), 1), (False, {object()}, 1),
    (False, (type('Control', (), {'projection_changes': False})(),), 0),
    (False, (type('Control', (), {'projection_changes': False})(), object()), 1),
])
def test_watcher_loop_uses_live_recipients(monkeypatch, stdio, peers, expected):
    from types import SimpleNamespace

    reads, loops = [], []
    monkeypatch.setattr(server, "_skin_watcher_started", False)
    monkeypatch.setattr(server, "_stdio_is_rpc_channel", stdio)
    monkeypatch.setattr(server, "_live_transports", peers)
    monkeypatch.setattr(server, "_note_skin_broadcast", lambda: None)
    monkeypatch.setattr(server, "_broadcast_skin_if_changed", lambda: None)
    monkeypatch.setattr(server, "_change_sigs", {})
    monkeypatch.setattr(server, "_change_checked_at", {})
    monkeypatch.setattr(server, "_CHANGE_WATCHES", {
        "sessions.changed": (0.5, lambda: reads.append("session"), dict),
    })

    def finish():
        raise SystemExit

    monkeypatch.setattr(server, "_wake_room_drivers", finish)
    monkeypatch.setattr(server.time, "sleep", lambda _s: None)
    monkeypatch.setattr(server.threading, "Thread", lambda target, **_kw: SimpleNamespace(
        start=lambda: loops.append(target)))
    server._ensure_skin_watcher()
    with pytest.raises(SystemExit):
        loops[0]()
    assert len(reads) == expected
