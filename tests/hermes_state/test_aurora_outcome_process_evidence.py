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


def test_a_reading_names_its_own_source_so_another_host_or_home_cannot_speak_for_the_owner(
        db, control_plane, sleeper, tmp_path, monkeypatch):
    """An Aurora chat can be refreshed (``hermes sessions outcome --refresh``) from a host or Hermes home that
    does not run its processes. That reader's inventory is empty while the owner's sleeper still runs, so every
    reading carries the source it is the complete inventory OF, and the control plane replaces only that
    source's items (its tests: another source's ``[]`` keeps the owner's running process)."""
    owner, other = tmp_path / "owner-home" / "processes.json", tmp_path / "other-home" / "processes.json"
    owner.parent.mkdir()
    owner.write_text(json.dumps([{
        "session_id": "proc_on_owner", "parent_session_id": "chat", "pid": sleeper.pid,
        "host_start_time": registry_module.process_registry._safe_host_start_time(sleeper.pid),
        "pid_scope": "host", "command": "sleep 60"}]))
    fixtures.turn(db)

    def refresh(checkpoint, host, trigger="manual"):
        monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: checkpoint)
        monkeypatch.setattr("socket.gethostname", lambda: host)
        so.refresh_outcome("chat", trigger, db=db)
        return control_plane[-1]

    first = refresh(owner, "host-a", "turn_end")
    assert _running(first) == ["process:proc_on_owner"]
    other_home = refresh(other, "host-a")
    other_host = refresh(owner.parent / "absent.json", "host-b")
    same_path_other_host = refresh(owner, "host-b")
    assert sleeper.poll() is None
    assert other_home["processes"] == [] and other_host["processes"] == []
    sources = [body["process_source"] for body in (first, other_home, other_host, same_path_other_host)]
    assert len(set(sources)) == 4, sources
    assert all(src and not any(ch.isspace() for ch in src) and len(src) <= 200 for src in sources)
    assert sources[0].startswith("host-a:") and str(tmp_path) not in "".join(sources)
    # The same host and home is one source across refreshes and triggers: its own later reading settles it.
    again = refresh(owner, "host-a", "notice")
    assert again["process_source"] == first["process_source"]


def test_an_unreadable_inventory_still_names_its_source(db, control_plane, tmp_path, monkeypatch):
    checkpoint = tmp_path / "processes.json"
    monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: checkpoint)
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    source = control_plane[-1]["process_source"]
    checkpoint.write_text("{not json")
    so.refresh_outcome("chat", "turn_end", db=db)
    assert "processes" not in control_plane[-1]
    assert control_plane[-1]["process_source"] == source


def test_a_source_that_cannot_be_named_sends_no_reading(db, control_plane, monkeypatch):
    def boom():
        raise OSError("no home")

    monkeypatch.setattr(registry_module, "_checkpoint_path", boom)
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert control_plane[-1] == {"trigger": "turn_end"}


def test_other_owner_and_no_process_send_a_complete_empty_reading(db, control_plane):
    registry_module.process_registry._running["proc_other"] = ProcessSession(
        id="proc_other", command="sleep 60", cwd="/", task_id="task", parent_session_id="other")
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert control_plane[-1]["processes"] == []
    assert control_plane[-1]["trigger"] == "turn_end"
    assert control_plane[-1]["process_source"]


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
