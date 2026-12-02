"""Tests for hermes_cli/desktop_invariant_canary.py and its always_on_rollover pre-switch gate."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from hermes_cli import always_on_rollover as ro
from hermes_cli import desktop_invariant_canary as canary


def _healthy_sessions() -> list[dict[str, Any]]:
    return [
        {
            "id": "sess_red_1",
            "kanban_blocked": 1,
            "kanban_running": 1,
            "kanban_timed_cards": [
                {"id": "default/t_run1", "title": "Running card", "state": "running", "since": 1796088000},
                {"id": "default/t_blk1", "title": "Blocked card", "state": "blocked", "since": 1796087000},
            ],
            "outcome": {
                "status": {
                    "kind": "decision",
                    "presentation": {"stripe": "stuck", "reason_codes": ["needs_you"]},
                }
            },
        },
        {
            "id": "sess_ext_only",
            "kanban_external": 1,
            "kanban_external_cards": [
                {
                    "task_id": "t_ci1",
                    "title": "Wait on CI",
                    "external": {"service": "GitHub Actions", "state": "external_running"},
                    "eta": {
                        "wait_kind": "ci",
                        "waited_since": 1796082000,
                        "expected_s": 300.0,
                        "estimate_source": "median",
                    },
                }
            ],
            "outcome": {
                "status": {
                    "kind": "waiting",
                    "presentation": {"stripe": "external", "reason_codes": ["external_wait"]},
                }
            },
        },
        {
            "id": "sess_plain",
            "message_count": 3,
        },
    ]


def _healthy_panel_changes(session_ids: list[str]) -> dict[str, Any]:
    bundles = {}
    for sid in session_ids:
        bundles[sid] = {
            "session": sid,
            "model": {
                "version": 1,
                "sections": {
                    "needs_you": [{"id": "t_blk1", "title": "Need decision"}],
                    "stuck": [],
                    "running": [],
                    "waiting": [],
                    "ready": [],
                    "done": [],
                },
            },
        }
    return {"feed": "session-panel", "profile": "default", "epoch": "e1", "rev": 1, "reset": True, "bundles": bundles}


def _healthy_lanes(*, source: str = "aurora", running: int = 2, ready: int = 0, fleet_cap: int = 16) -> dict[str, Any]:
    return {
        "configured": True,
        "source": source,
        "totals": {
            "running": running,
            "ready": ready,
            "held": 0,
            "blocked_on_you": 1,
            "not_ready": 5,
            "open": running + ready + 6,
            "fleet_cap": fleet_cap,
            "fleet_running": running,
        },
        "sidebar": {"idle_lanes": [], "fleet_cap": fleet_cap, "fleet_running": running},
        "lanes": {"default": {"name": "default", "paused": False, "running": running, "ready": ready}},
    }


def _make_doubles(
    *,
    sessions_body: Any = None,
    sessions_status: int = 200,
    changes_fn=None,
    changes_status: int = 200,
    lanes_body: Any = None,
    lanes_status: int = 200,
):
    if sessions_body is None:
        sessions_body = {"sessions": _healthy_sessions(), "total": 3}
    if lanes_body is None:
        lanes_body = _healthy_lanes()

    def fake_get(port: int, path: str, timeout: float):
        if path.startswith("/api/sessions"):
            return sessions_status, 0.01, sessions_body
        if path == "/api/plugins/lanes/v1/lanes":
            return lanes_status, 0.01, lanes_body
        return 404, 0.01, {"detail": "not found"}

    def fake_post(port: int, path: str, payload: dict[str, Any]):
        if path == "/api/plugins/session-panel/changes":
            if changes_fn is not None:
                return changes_status, 0.01, changes_fn(payload)
            return changes_status, 0.01, _healthy_panel_changes(payload.get("sessions") or [])
        return 404, 0.01, {"detail": "not found"}

    return fake_get, fake_post


def _make_fake_proc(
    tmp_path: Path,
    pid: int,
    fd_targets: list[str],
    environ_map: dict[str, str] | None = None,
) -> Path:
    proc_root = tmp_path / "proc"
    fd_dir = proc_root / str(pid) / "fd"
    fd_dir.mkdir(parents=True)
    for idx, target in enumerate(fd_targets, start=3):
        (fd_dir / str(idx)).symlink_to(target)
    if environ_map is not None:
        raw = b"".join(f"{k}={v}\0".encode() for k, v in environ_map.items())
        (proc_root / str(pid) / "environ").write_bytes(raw)
    return proc_root


class _StubBackendServer:
    """Real loopback HTTP server for end-to-end canary + Roller tests."""

    def __init__(self, *, token: str, routes_get: dict[str, tuple[int, Any]], routes_post: dict[str, Any]):
        self.token = token
        self.routes_get = routes_get
        self.routes_post = routes_post
        self.seen_tokens: list[str] = []
        self.seen_paths: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                outer.seen_tokens.append(self.headers.get("X-Hermes-Session-Token", ""))
                outer.seen_paths.append(f"GET {self.path}")
                status, body = outer.routes_get.get(self.path, (200, {}))
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                outer.seen_tokens.append(self.headers.get("X-Hermes-Session-Token", ""))
                outer.seen_paths.append(f"POST {self.path}")
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length)) if length else {}
                handler = outer.routes_post.get(self.path)
                if callable(handler):
                    status, body = handler(payload)
                elif handler is not None:
                    status, body = handler
                else:
                    status, body = 404, {"detail": "not found"}
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


# ── Passing & CLI scenarios ──────────────────────────────────────────────────────────────────────────


def test_canary_passes_end_to_end_via_http_and_cli(tmp_path, capsys):
    token = "a" * 64
    token_file = tmp_path / "token"
    token_file.write_text(token, encoding="utf-8")
    proc_root = _make_fake_proc(
        tmp_path,
        pid=4321,
        fd_targets=[
            "/srv/fake-home/.hermes/cron/executions.db",
            "/srv/fake-home/.hermes/async-delegations.db",
            "/srv/fake-home/.hermes/account_usage_selection.sqlite3",
            "socket:[12345]",
        ],
        environ_map={"HERMES_AURORA_PRIMARY": "1", "HERMES_AURORA_KANBAN": "1"},
    )
    server = _StubBackendServer(
        token=token,
        routes_get={
            "/api/sessions?limit=100": (200, {"sessions": _healthy_sessions(), "total": 3}),
            "/api/plugins/lanes/v1/lanes": (200, _healthy_lanes()),
        },
        routes_post={
            "/api/plugins/session-panel/changes": lambda payload: (
                200,
                _healthy_panel_changes(payload.get("sessions") or []),
            ),
        },
    )
    try:
        rc = canary.main([
            "--port", str(server.port),
            "--token-file", str(token_file),
            "--pid", "4321",
            "--proc", str(proc_root),
        ])
    finally:
        server.close()

    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["failures"] == []
    assert report["warnings"] == []
    assert report["elapsed_s"] < 3.0
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["sessions_reachable"]["status"] == "pass"
    assert by_name["aurora_zero_sqlite_fds"]["status"] == "pass"
    assert by_name["no_empty_red_sessions"]["status"] == "pass"
    assert by_name["timers_and_eta_invariants"]["status"] == "pass"
    assert by_name["lanes_fleet_sanity"]["status"] == "pass"
    assert all(tok == token for tok in server.seen_tokens)


# ── Failing scenarios ────────────────────────────────────────────────────────────────────────────────


def test_canary_fails_on_empty_red_session():
    get, post = _make_doubles(
        changes_fn=lambda payload: {
            "bundles": {
                "sess_red_1": {
                    "session": "sess_red_1",
                    "model": {"sections": {"needs_you": [], "stuck": [], "waiting": [{"id": "t1"}]}},
                }
            }
        }
    )
    report = canary.run_canary(port=9149, get=get, post=post, aurora_primary=False, aurora_kanban=True)
    assert report["ok"] is False
    assert any("no_empty_red_sessions" in f and "sess_red_1" in f for f in report["failures"])


def test_canary_accepts_stuck_rows_for_red_session():
    get, post = _make_doubles(
        changes_fn=lambda payload: {
            "bundles": {
                "sess_red_1": {
                    "session": "sess_red_1",
                    "model": {"sections": {"needs_you": [], "stuck": [{"id": "t_blk1"}]}},
                }
            }
        }
    )
    report = canary.run_canary(port=9149, get=get, post=post, aurora_primary=False, aurora_kanban=True)
    assert report["ok"] is True


def test_canary_waits_for_cold_session_panel_bundles_to_populate():
    sessions = [
        *_healthy_sessions(),
        {
            "id": "sess_red_2",
            "kanban_blocked": 2,
            "kanban_timed_cards": [{"id": "default/t_blk2", "state": "blocked", "since": 1796087000}],
            "outcome": {"status": {"kind": "decision", "presentation": {"stripe": "stuck"}}},
        },
    ]
    calls = {"n": 0}

    def warming_changes(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"feed": "session-panel", "rev": 1, "reset": True, "bundles": {}}
        if calls["n"] == 2:
            return {
                "feed": "session-panel",
                "rev": 2,
                "reset": True,
                "bundles": _healthy_panel_changes(["sess_red_1"])["bundles"],
            }
        return _healthy_panel_changes(payload.get("sessions") or [])

    get, post = _make_doubles(sessions_body={"sessions": sessions}, changes_fn=warming_changes)
    report = canary.run_canary(
        port=9149,
        get=get,
        post=post,
        aurora_primary=False,
        aurora_kanban=True,
        timeout_s=2.0,
        panel_poll_interval_s=0.01,
    )
    assert report["ok"] is True
    assert calls["n"] == 3
    check = next(c for c in report["checks"] if c["name"] == "no_empty_red_sessions")
    assert check["status"] == "pass"
    assert check["attempts"] == 3
    assert "after 3 attempts" in check["detail"]


def test_canary_fails_when_cold_session_panel_stays_unpopulated_past_deadline():
    calls = {"n": 0}

    def always_cold(_payload):
        calls["n"] += 1
        return {"feed": "session-panel", "rev": 1, "reset": True, "bundles": {}}

    get, post = _make_doubles(changes_fn=always_cold)
    report = canary.run_canary(
        port=9149,
        get=get,
        post=post,
        aurora_primary=False,
        aurora_kanban=True,
        timeout_s=0.2,
        panel_poll_interval_s=0.02,
    )
    assert report["ok"] is False
    assert calls["n"] >= 2
    assert any("no_empty_red_sessions" in f and "has_model=False" in f for f in report["failures"])
    check = next(c for c in report["checks"] if c["name"] == "no_empty_red_sessions")
    assert check["attempts"] == calls["n"]


def test_canary_fails_fast_when_cold_session_warms_up_with_empty_red_model():
    calls = {"n": 0}

    def cold_then_empty(_payload):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"feed": "session-panel", "rev": 1, "reset": True, "bundles": {}}
        return {
            "feed": "session-panel",
            "rev": 2,
            "reset": True,
            "bundles": {
                "sess_red_1": {
                    "session": "sess_red_1",
                    "model": {"sections": {"needs_you": [], "stuck": [], "waiting": [{"id": "t1"}]}},
                }
            },
        }

    get, post = _make_doubles(changes_fn=cold_then_empty)
    report = canary.run_canary(
        port=9149,
        get=get,
        post=post,
        aurora_primary=False,
        aurora_kanban=True,
        timeout_s=15.0,
        panel_poll_interval_s=0.01,
    )
    assert report["ok"] is False
    assert calls["n"] == 2
    assert report["elapsed_s"] < 1.0
    assert any("has_model=True, needs_you=0, stuck=0" in f for f in report["failures"])


def test_canary_fails_fast_on_already_populated_empty_red_session():
    calls = {"n": 0}

    def populated_empty(_payload):
        calls["n"] += 1
        return {
            "bundles": {
                "sess_red_1": {
                    "session": "sess_red_1",
                    "model": {"sections": {"needs_you": [], "stuck": []}},
                }
            }
        }

    get, post = _make_doubles(changes_fn=populated_empty)
    report = canary.run_canary(
        port=9149,
        get=get,
        post=post,
        aurora_primary=False,
        aurora_kanban=True,
        timeout_s=15.0,
        panel_poll_interval_s=0.05,
    )
    assert report["ok"] is False
    assert calls["n"] == 1
    assert report["elapsed_s"] < 1.0


def test_canary_fails_when_kanban_timed_cards_missing_or_invalid():
    sessions = [
        {
            "id": "sess_running_no_timer",
            "kanban_running": 2,
            # missing kanban_timed_cards!
        },
        {
            "id": "sess_blocked_bad_since",
            "kanban_blocked": 1,
            "kanban_timed_cards": [{"id": "default/t1", "state": "blocked", "since": 0}],
        },
    ]
    get, post = _make_doubles(sessions_body={"sessions": sessions})
    report = canary.run_canary(port=9149, get=get, post=post, aurora_primary=False, aurora_kanban=True)
    assert report["ok"] is False
    assert any("sess_running_no_timer" in f and "kanban_timed_cards" in f for f in report["failures"])
    assert any("sess_blocked_bad_since" in f and "since=0" in f for f in report["failures"])


def test_canary_fails_on_missing_external_stripe_and_bad_eta():
    sessions = [
        {
            "id": "sess_wrong_stripe",
            "kanban_external_cards": [
                {
                    "task_id": "t_deploy",
                    "eta": {"wait_kind": "deploy", "waited_since": 1796082000},
                }
            ],
            "outcome": {
                "status": {
                    "kind": "waiting",
                    "presentation": {"stripe": "waiting", "reason_codes": ["waiting"]},
                }
            },
        },
        {
            "id": "sess_bad_eta",
            "kanban_external_cards": [
                {
                    "task_id": "t_bad",
                    "eta": {"wait_kind": "bogus", "waited_since": float("nan")},
                }
            ],
            "outcome": {
                "status": {
                    "kind": "waiting",
                    "presentation": {"stripe": "external"},
                }
            },
        },
    ]
    get, post = _make_doubles(sessions_body={"sessions": sessions})
    report = canary.run_canary(port=9149, get=get, post=post, aurora_primary=False, aurora_kanban=True)
    assert report["ok"] is False
    assert any("sess_wrong_stripe" in f and "expected 'external'" in f for f in report["failures"])
    assert any("sess_bad_eta" in f and "wait_kind='bogus'" in f for f in report["failures"])
    assert any("sess_bad_eta" in f and "waited_since=nan" in f for f in report["failures"])


def test_canary_does_not_false_positive_on_running_or_external_down_sessions():
    sessions = [
        {
            "id": "sess_running_kind",
            "kanban_external_cards": [
                {"task_id": "t_dep", "eta": {"wait_kind": "deploy", "waited_since": 1796082000}}
            ],
            "outcome": {
                "status": {
                    "kind": "running",
                    "presentation": {"stripe": "waiting", "reason_codes": ["linked_work_running"]},
                }
            },
        },
        {
            "id": "sess_ext_down",
            "kanban_external_down": 1,
            "kanban_external_cards": [
                {"task_id": "t_ci", "eta": {"wait_kind": "ci", "waited_since": 1796082000}}
            ],
            "outcome": {
                "status": {
                    "kind": "waiting",
                    "presentation": {"stripe": "stuck", "reason_codes": ["external_down"]},
                }
            },
        },
    ]
    get, post = _make_doubles(sessions_body={"sessions": sessions})
    report = canary.run_canary(port=9149, get=get, post=post, aurora_primary=False, aurora_kanban=True)
    assert report["ok"] is True


@pytest.mark.parametrize(
    "leaked_path",
    [
        "/srv/fake-home/.hermes/state.db",
        "/srv/fake-home/.hermes/state.db-wal",
        "/srv/fake-home/.hermes/kanban.db",
        "/srv/fake-home/.hermes/kanban/boards/bb/kanban.db",
        "/srv/fake-home/.hermes/kanban/boards/bb/kanban.db-shm",
        "/srv/fake-home/.hermes/kanban/sync-shadow/default.db",
        "/srv/fake-home/.hermes/kanban/sync-shadow/runners.db-wal",
        "/srv/fake-home/.hermes/kanban/origin-ledger.db",
        "/srv/fake-home/.hermes/kanban.db (deleted)",
    ],
)
def test_canary_fails_on_leaked_sqlite_fd_under_aurora_primary(tmp_path, leaked_path):
    proc_root = _make_fake_proc(
        tmp_path,
        pid=9999,
        fd_targets=[
            "/srv/fake-home/.hermes/cron/executions.db",
            "/srv/fake-home/.hermes/async-delegations.db",
            leaked_path,
        ],
    )
    get, post = _make_doubles()
    report = canary.run_canary(
        port=9149,
        pid=9999,
        proc_root=proc_root,
        get=get,
        post=post,
        environ={"HERMES_AURORA_PRIMARY": "1"},
    )
    assert report["ok"] is False
    assert any("aurora_zero_sqlite_fds" in f and leaked_path in f for f in report["failures"])


def test_canary_skips_sqlite_fd_check_when_aurora_primary_disabled(tmp_path):
    proc_root = _make_fake_proc(tmp_path, pid=9999, fd_targets=["/srv/fake-home/.hermes/kanban.db"])
    get, post = _make_doubles()
    report = canary.run_canary(
        port=9149,
        pid=9999,
        proc_root=proc_root,
        get=get,
        post=post,
        environ={},
    )
    assert report["ok"] is True
    fd_check = next(c for c in report["checks"] if c["name"] == "aurora_zero_sqlite_fds")
    assert fd_check["status"] == "skip"


def test_canary_lanes_source_and_idle_fleet_warning():
    # Non-aurora source fails when Aurora is enabled
    get_bad, post_bad = _make_doubles(lanes_body=_healthy_lanes(source="sqlite"))
    bad = canary.run_canary(port=9149, get=get_bad, post=post_bad, aurora_primary=False, aurora_kanban=True)
    assert bad["ok"] is False
    assert any("source='sqlite'" in f for f in bad["failures"])

    # Online workers + unblocked ready cards while running == 0 is a WARNING (not fatal)
    get_warn, post_warn = _make_doubles(lanes_body=_healthy_lanes(source="aurora", running=0, ready=4, fleet_cap=16))
    warned = canary.run_canary(port=9149, get=get_warn, post=post_warn, aurora_primary=False, aurora_kanban=True)
    assert warned["ok"] is True
    assert len(warned["warnings"]) == 1
    assert "4 unblocked ready card(s) while running=0" in warned["warnings"][0]
    lanes_check = next(c for c in warned["checks"] if c["name"] == "lanes_fleet_sanity")
    assert lanes_check["status"] == "warn"


def test_canary_fails_on_unreachable_or_empty_sessions():
    get_500, post_500 = _make_doubles(sessions_status=503, sessions_body={"detail": "down"})
    r1 = canary.run_canary(port=9149, get=get_500, post=post_500, aurora_primary=False, aurora_kanban=False)
    assert r1["ok"] is False
    assert any("sessions_reachable" in f for f in r1["failures"])

    get_empty, post_empty = _make_doubles(sessions_body={"sessions": []})
    r2 = canary.run_canary(port=9149, get=get_empty, post=post_empty, aurora_primary=False, aurora_kanban=False)
    assert r2["ok"] is False
    assert any("empty session list" in f for f in r2["failures"])


# ── always_on_rollover pre-switch gate integration ───────────────────────────────────────────────────


class _RollHost:
    """Minimal systemctl stand-in paired with real loopback HTTP servers."""

    def __init__(self, *, running_ports: set[int]):
        self.running = set(running_ports)
        self.calls: list[tuple[str, ...]] = []

    def systemctl(self, *args, timeout=60):
        self.calls.append(args)
        ports = [int(m.group(1)) for a in args if (m := ro.BACKEND_UNIT_RE.fullmatch(a))]
        port = ports[0] if ports else None
        action = args[0] if args else ""
        if action == "is-active":
            out = "active" if port in self.running else "inactive"
        elif action == "start" and port is not None:
            self.running.add(port)
            out = ""
        elif action == "stop" and port is not None:
            self.running.discard(port)
            out = ""
        elif action == "show":
            out = "0"  # no real systemd pid in unit test
        else:
            out = ""
        return subprocess.CompletedProcess(args, 0, out, "")


def _build_roll_server(*, token: str, commit: str, healthy_panel: bool) -> _StubBackendServer:
    def changes_handler(payload):
        if healthy_panel:
            return 200, _healthy_panel_changes(payload.get("sessions") or [])
        return 200, {
            "bundles": {
                "sess_red_1": {
                    "session": "sess_red_1",
                    "model": {"sections": {"needs_you": [], "stuck": []}},
                }
            }
        }

    return _StubBackendServer(
        token=token,
        routes_get={
            "/api/health": (200, {"ok": True, "commit": commit}),
            "/api/ssh/ownership": (200, {"runtimeIntact": True}),
            "/api/plugins/kanban/boards": (200, {"boards": []}),
            "/api/sessions?limit=100": (200, {"sessions": _healthy_sessions(), "total": 3}),
            "/api/plugins/lanes/v1/lanes": (200, _healthy_lanes()),
        },
        routes_post={"/api/plugins/session-panel/changes": changes_handler},
    )


def test_rollover_aborts_switch_when_pre_switch_canary_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv(ro.ENV_SKIP_CANARY, raising=False)
    monkeypatch.setattr(ro, "_port_listening", lambda port: False)

    token = "b" * 64
    old_srv = _build_roll_server(token=token, commit="a" * 40, healthy_panel=True)
    bad_srv = _build_roll_server(token=token, commit="c" * 40, healthy_panel=False)
    try:
        ro.write_active(old_srv.port)
        host = _RollHost(running_ports={old_srv.port})
        roller = ro.Roller(
            token=token,
            checkout=None,
            marker=tmp_path / "no-marker",
            systemctl=host.systemctl,
            ports=(old_srv.port, bad_srv.port),
            boot_timeout_s=5.0,
            warm_cap_s=5.0,
        )
        roller.head = lambda: "c" * 40  # type: ignore[method-assign]

        assert roller.roll("commit drift") is False
        # Proxy must stay on the previous healthy backend!
        active = ro.read_active()
        assert active is not None
        assert active["port"] == old_srv.port
        assert active["warming"] == []
        assert ("stop", "--no-block", ro.backend_unit(bad_srv.port)) in host.calls
        stderr = capsys.readouterr().err
        assert "pre-switch canary FAILED" in stderr
        assert "no_empty_red_sessions" in stderr
        assert "sess_red_1" in stderr
        # Verify warming ran before the canary ran
        assert any(p.startswith("GET /api/status") for p in bad_srv.seen_paths)
        assert "POST /api/plugins/session-panel/changes" in bad_srv.seen_paths
    finally:
        old_srv.close()
        bad_srv.close()


def test_rollover_switches_when_pre_switch_canary_passes(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv(ro.ENV_SKIP_CANARY, raising=False)
    monkeypatch.setattr(ro, "_port_listening", lambda port: False)

    token = "c" * 64
    old_srv = _build_roll_server(token=token, commit="a" * 40, healthy_panel=True)
    good_srv = _build_roll_server(token=token, commit="d" * 40, healthy_panel=True)
    try:
        ro.write_active(old_srv.port)
        host = _RollHost(running_ports={old_srv.port})
        roller = ro.Roller(
            token=token,
            checkout=None,
            marker=tmp_path / "no-marker",
            systemctl=host.systemctl,
            ports=(old_srv.port, good_srv.port),
            boot_timeout_s=5.0,
            warm_cap_s=5.0,
        )
        roller.head = lambda: "d" * 40  # type: ignore[method-assign]

        assert roller.roll("commit drift") is True
        active = ro.read_active()
        assert active is not None
        assert active["port"] == good_srv.port
        assert active["warming"] == []
        stderr = capsys.readouterr().err
        assert "pre-switch canary passed" in stderr
    finally:
        old_srv.close()
        good_srv.close()


def test_rollover_skip_canary_env_flag_bypasses_gate(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setenv(ro.ENV_SKIP_CANARY, "1")
    monkeypatch.setattr(ro, "_port_listening", lambda port: False)

    token = "d" * 64
    old_srv = _build_roll_server(token=token, commit="a" * 40, healthy_panel=True)
    bad_srv = _build_roll_server(token=token, commit="e" * 40, healthy_panel=False)
    try:
        ro.write_active(old_srv.port)
        host = _RollHost(running_ports={old_srv.port})
        roller = ro.Roller(
            token=token,
            checkout=None,
            marker=tmp_path / "no-marker",
            systemctl=host.systemctl,
            ports=(old_srv.port, bad_srv.port),
            boot_timeout_s=5.0,
            warm_cap_s=5.0,
        )
        roller.head = lambda: "e" * 40  # type: ignore[method-assign]

        assert roller.roll("emergency skip") is True
        active = ro.read_active()
        assert active is not None
        assert active["port"] == bad_srv.port
        stderr = capsys.readouterr().err
        assert "skipping pre-switch canary" in stderr
        assert "POST /api/plugins/session-panel/changes" not in bad_srv.seen_paths
    finally:
        old_srv.close()
        bad_srv.close()


def test_rollover_switches_after_cold_session_panel_warms_up(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv(ro.ENV_SKIP_CANARY, raising=False)
    monkeypatch.setattr(ro, "_port_listening", lambda port: False)
    monkeypatch.setattr(canary, "DEFAULT_PANEL_POLL_INTERVAL_S", 0.01)

    token = "e" * 64
    calls = {"n": 0}

    def warming_changes(payload):
        calls["n"] += 1
        if calls["n"] < 3:
            return 200, {"feed": "session-panel", "rev": calls["n"], "reset": True, "bundles": {}}
        return 200, _healthy_panel_changes(payload.get("sessions") or [])

    old_srv = _build_roll_server(token=token, commit="a" * 40, healthy_panel=True)
    cold_srv = _StubBackendServer(
        token=token,
        routes_get={
            "/api/health": (200, {"ok": True, "commit": "f" * 40}),
            "/api/ssh/ownership": (200, {"runtimeIntact": True}),
            "/api/plugins/kanban/boards": (200, {"boards": []}),
            "/api/sessions?limit=100": (200, {"sessions": _healthy_sessions(), "total": 3}),
            "/api/plugins/lanes/v1/lanes": (200, _healthy_lanes()),
        },
        routes_post={"/api/plugins/session-panel/changes": warming_changes},
    )
    try:
        ro.write_active(old_srv.port)
        host = _RollHost(running_ports={old_srv.port})
        roller = ro.Roller(
            token=token,
            checkout=None,
            marker=tmp_path / "no-marker",
            systemctl=host.systemctl,
            ports=(old_srv.port, cold_srv.port),
            boot_timeout_s=5.0,
            warm_cap_s=5.0,
        )
        roller.head = lambda: "f" * 40  # type: ignore[method-assign]

        assert roller.roll("commit drift") is True
        assert calls["n"] == 3
        active = ro.read_active()
        assert active is not None
        assert active["port"] == cold_srv.port
        stderr = capsys.readouterr().err
        assert "pre-switch canary passed" in stderr
    finally:
        old_srv.close()
        cold_srv.close()


def test_canary_allows_cold_sessions_and_lanes_timeout_budget():
    seen_timeouts: dict[str, float] = {}
    base_get, post = _make_doubles()

    def recording_get(port: int, path: str, timeout: float):
        seen_timeouts[path] = timeout
        return base_get(port, path, timeout)

    report = canary.run_canary(
        port=9149,
        get=recording_get,
        post=post,
        aurora_primary=False,
        aurora_kanban=True,
        timeout_s=15.0,
    )
    assert report["ok"] is True
    assert seen_timeouts["/api/sessions?limit=100"] == pytest.approx(5.0, abs=0.05)
    assert seen_timeouts["/api/plugins/lanes/v1/lanes"] == pytest.approx(3.0, abs=0.05)
