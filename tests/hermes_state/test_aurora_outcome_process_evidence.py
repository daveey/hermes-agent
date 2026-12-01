"""Aurora-primary outcome refresh must carry this host's process evidence to the control plane. [daveey]

The control plane computes the canonical status but has no process registry: without the gateway's reading a
chat whose own background processes still ran was stored ``done`` (t_1ecbf9819c2043d2). These drive the real
``refresh_outcome`` -> ``refresh_session_outcome`` HTTP body through the real registry, checkpoint and
snapshot readers, against a mock control-plane transport.
"""

from __future__ import annotations

import json
import subprocess

import httpx
import pytest

import hermes_state_outcome as so
from hermes_cli import aurora_sessions
from tools import process_registry as registry_module
from tools.process_registry import ProcessSession
from tests.hermes_state import test_session_status_refresh as fixtures

board = fixtures.board
receipts = fixtures.receipts
db = fixtures.db


@pytest.fixture
def control_plane(monkeypatch):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/chat/refresh-outcome"
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"session_id": "chat", "changed": True,
                                         "outcome": {"kind": "waiting", "source": "turn_end", "at": 1.0}})

    monkeypatch.setattr(aurora_sessions, "is_aurora_primary_enabled", lambda: True)
    aurora_sessions.set_http_client_for_tests(httpx.Client(base_url="http://cp.test", transport=httpx.MockTransport(handler)))
    yield bodies
    aurora_sessions.set_http_client_for_tests(None)


@pytest.fixture
def sleeper():
    proc = subprocess.Popen(["sleep", "60"])
    yield proc
    proc.kill()
    proc.wait()


def _running(body: dict) -> list[str]:
    return [p["id"] for p in body["processes"] if p["state"] == "running"]


def test_detached_persist_on_release_registry_process_is_sent_running(db, control_plane, sleeper):
    registry = registry_module.process_registry
    live = ProcessSession(id="proc_live", command="bb-land --wait", cwd="/", task_id="task", parent_session_id="chat",
                          pid=sleeper.pid, pid_scope="host", detached=True, persist_on_release=True,
                          notify_on_complete=True, host_start_time=registry._safe_host_start_time(sleeper.pid))
    registry._running[live.id] = live
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert _running(control_plane[-1]) == ["process:proc_live"]
    assert "processes_error" not in control_plane[-1]
    # ``hermes sessions outcome --refresh`` (manual) carries the same evidence.
    so.refresh_outcome("chat", "manual", db=db)
    assert _running(control_plane[-1]) == ["process:proc_live"]

    # Exit, collected by the reader: the next refresh (the completion notice) reports it settled.
    live.exited, live.exit_code = True, 0
    del registry._running[live.id]
    registry._finished[live.id] = live
    so.refresh_outcome("chat", "notice", db=db)
    assert _running(control_plane[-1]) == []
    assert [p["state"] for p in control_plane[-1]["processes"]] == ["succeeded"]


def test_checkpoint_only_process_is_sent_running(db, control_plane, sleeper, tmp_path, monkeypatch):
    checkpoint = tmp_path / "processes.json"
    checkpoint.write_text(json.dumps([{
        "session_id": "proc_foreign", "parent_session_id": "chat", "pid": sleeper.pid,
        "host_start_time": registry_module.process_registry._safe_host_start_time(sleeper.pid),
        "pid_scope": "host", "command": "sleep 600"}]))
    monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: checkpoint)
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert _running(control_plane[-1]) == ["process:proc_foreign"]


def test_other_owner_and_no_process_send_a_complete_empty_reading(db, control_plane):
    registry_module.process_registry._running["proc_other"] = ProcessSession(
        id="proc_other", command="sleep 60", cwd="/", task_id="task", parent_session_id="other")
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert control_plane[-1]["processes"] == []
    assert control_plane[-1]["trigger"] == "turn_end"


def test_unreadable_processes_are_an_error_never_an_empty_list(db, control_plane, tmp_path, monkeypatch):
    checkpoint = tmp_path / "processes.json"
    checkpoint.write_text("{not json")
    monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: checkpoint)
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert "processes" not in control_plane[-1]
    assert control_plane[-1]["processes_error"].startswith("process_read_failed:")


def test_declared_outcome_refresh_carries_process_evidence(db, control_plane, monkeypatch, sleeper):
    registry = registry_module.process_registry
    registry._running["proc_live"] = ProcessSession(
        id="proc_live", command="sleep 60", cwd="/", task_id="task", parent_session_id="chat")
    monkeypatch.setattr(aurora_sessions, "get_session_outcome", lambda sid: {"outcome": {"kind": "done"}})
    monkeypatch.setattr(aurora_sessions, "set_session_outcome", lambda sid, outcome: {"outcome": outcome})
    fixtures.turn(db)
    so.declare_outcome("chat", {"kind": "done", "summary": "finished"}, db=db)
    assert control_plane[-1]["trigger"] == "declared"
    assert _running(control_plane[-1]) == ["process:proc_live"]
