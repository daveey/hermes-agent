"""Aurora-primary outcome refresh must carry this host's process evidence to the control plane. [daveey]

The control plane computes the canonical status but has no process registry: without the gateway's reading a
chat whose own background processes still ran was stored ``done`` (t_1ecbf9819c2043d2). These drive the real
``refresh_outcome`` -> ``refresh_session_outcome`` HTTP body through the real registry, checkpoint and
snapshot readers, against a mock control-plane transport.
"""

from __future__ import annotations

import errno
import json
import subprocess

import httpx
import pytest

import hermes_state_outcome as so
import hermes_state_session_status_snapshot as snapshot
from hermes_state_process_checkpoint import checkpoint_items
from hermes_cli import aurora_sessions
from tools import process_registry as registry_module
from tools.process_registry import ProcessSession
from tests.hermes_state import test_session_status_refresh as fixtures

board = fixtures.board
receipts = fixtures.receipts
db = fixtures.db


class _Bodies(list):
    """Request bodies the mock control plane received; ``open`` is what it answers as the caller's source's
    open processes (the real service's ``process_source_open``)."""

    open: list = []


@pytest.fixture
def control_plane(monkeypatch):
    bodies = _Bodies()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/chat/refresh-outcome"
        bodies.append(json.loads(request.content))
        answer = {"session_id": "chat", "changed": True, "outcome": {"kind": "waiting", "source": "turn_end", "at": 1.0}}
        if "process_source" in bodies[-1]:
            answer["process_source_open"] = bodies.open
        return httpx.Response(200, json=answer)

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


def _live(sleeper, pid_id="proc_live") -> ProcessSession:
    registry = registry_module.process_registry
    return ProcessSession(id=pid_id, command="bb-land --wait", cwd="/", task_id="task", parent_session_id="chat",
                          pid=sleeper.pid, pid_scope="host", detached=True, persist_on_release=True,
                          notify_on_complete=True, host_start_time=registry._safe_host_start_time(sleeper.pid))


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
    # With how any later interpreter of this home can prove it dead.
    assert (control_plane[-1]["processes"][0]["pid"], control_plane[-1]["processes"][0]["birth"]) == (
        sleeper.pid, live.host_start_time)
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
    assert control_plane[-1]["processes"][0]["pid"] == sleeper.pid and control_plane[-1]["processes"][0]["birth"] > 0


def test_a_reading_names_its_own_source_so_another_host_or_home_cannot_speak_for_the_owner(
        db, control_plane, sleeper, tmp_path, monkeypatch):
    """An Aurora chat can be refreshed (``hermes sessions outcome --refresh``) from a host or Hermes home that
    does not run its processes. A reading carries the source it speaks for, and the control plane changes
    only the processes it names under that source: a reader that knows nothing names nothing."""
    owner, other = tmp_path / "owner-home" / "processes.json", tmp_path / "other-home" / "processes.json"
    owner.parent.mkdir()
    owner.write_text(json.dumps([{
        "session_id": "proc_on_owner", "parent_session_id": "chat", "pid": sleeper.pid,
        "host_start_time": registry_module.process_registry._safe_host_start_time(sleeper.pid),
        "pid_scope": "host", "command": "sleep 60"}]))
    fixtures.turn(db)
    sources = []

    def refresh(checkpoint, host, trigger="manual"):
        monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: checkpoint)
        monkeypatch.setattr("socket.gethostname", lambda: host)
        with so._db_scope(db) as handle:
            sources.append(snapshot._process_source(handle))
        so.refresh_outcome("chat", trigger, db=db)
        return control_plane[-1]

    first = refresh(owner, "host-a", "turn_end")
    assert _running(first) == ["process:proc_on_owner"]
    other_home = refresh(other, "host-a")
    other_host = refresh(owner.parent / "absent.json", "host-b")
    same_path_other_host = refresh(owner, "host-b")
    assert sleeper.poll() is None
    # Nothing known there: nothing named, under their own source.
    assert other_home == {"trigger": "manual", "process_source": sources[1], "processes": []}
    assert other_host == {"trigger": "manual", "process_source": sources[2], "processes": []}
    assert first["process_source"] == sources[0] and same_path_other_host["process_source"] == sources[3]
    assert len(set(sources)) == 4, sources
    assert all(src and not any(ch.isspace() for ch in src) and len(src) <= 200 for src in sources)
    assert sources[0].startswith("host-a:") and str(tmp_path) not in "".join(sources)
    # The same host and home is one source across refreshes and triggers: its own later reading settles it.
    again = refresh(owner, "host-a", "notice")
    assert again["process_source"] == first["process_source"]


def test_a_same_home_interpreter_that_knows_nothing_names_nothing_and_settles_only_a_proven_exit(
        db, control_plane, sleeper, tmp_path, monkeypatch):
    """Review of 07cb0793b8: checkpoint publication is best-effort, so after a failed first write (ENOSPC)
    the file is absent while the owning interpreter still supervises a live process. Another interpreter of
    the same host and home (a CLI ``--refresh``) has an empty registry and reads no checkpoint. Its reading
    names nothing (the control plane removes nothing by omission), and it names the process ``gone`` only
    once the pid the owner reported is dead."""
    checkpoint = tmp_path / "home" / "processes.json"
    checkpoint.parent.mkdir()
    monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: checkpoint)
    owner = registry_module.process_registry
    live = _live(sleeper)
    owner._running[live.id] = live

    def enospc(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    import utils
    with monkeypatch.context() as full_disk:
        full_disk.setattr(utils, "atomic_json_write", enospc)
        owner._write_checkpoint()  # the production writer: the failure is swallowed, no file appears
    assert not checkpoint.exists()
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    reported = control_plane[-1]
    assert _running(reported) == ["process:proc_live"]
    control_plane.open = [{"kind": "process", **reported["processes"][0]}]  # what the control plane now holds

    foreign = registry_module.ProcessRegistry()  # a second interpreter: same host, same home, own registry
    with monkeypatch.context() as second:
        second.setattr(registry_module, "process_registry", foreign)
        for trigger in ("manual", "turn_end"):
            sent = len(control_plane)
            so.refresh_outcome("chat", trigger, db=db)
            assert sleeper.poll() is None
            # One request, naming nothing: the process is alive, so nothing says it ended.
            assert control_plane[sent:] == [
                {"trigger": trigger, "process_source": reported["process_source"], "processes": []}]
        # The owning interpreter died without reporting the exit (a gateway restart); the process then ends.
        sleeper.kill()
        sleeper.wait()
        sent = len(control_plane)
        so.refresh_outcome("chat", "manual", db=db)
        assert control_plane[sent:] == [
            {"trigger": "manual", "process_source": reported["process_source"], "processes": []},
            {"trigger": "manual", "process_source": reported["process_source"],
             "processes": [{"id": "process:proc_live", "state": "gone"}]}]


def test_gone_needs_proof_a_live_or_unprovable_process_is_never_named(db, control_plane, sleeper, monkeypatch):
    registry = registry_module.process_registry
    live = _live(sleeper)
    registry._running[live.id] = live
    fixtures.turn(db)
    birth = live.host_start_time
    control_plane.open = [
        {"kind": "process", "id": "process:proc_live", "state": "running", "pid": 1, "birth": 1},  # named by the reading
        {"kind": "process", "id": "process:proc_alive", "state": "running", "pid": sleeper.pid, "birth": birth},
        {"kind": "process", "id": "process:proc_reused", "state": "running", "pid": sleeper.pid, "birth": birth + 1},
        {"kind": "process", "id": "process:proc_no_proof", "state": "running"},
        {"kind": "process", "id": "process:proc_half", "state": "running", "pid": 2 ** 22 + 7},
        {"kind": "process", "id": "process:proc_bool", "state": "running", "pid": True, "birth": True},
        "garbage",
    ]
    so.refresh_outcome("chat", "turn_end", db=db)
    # A pid whose start time differs is another process: ours ended. Everything else proves nothing.
    assert control_plane[-1]["processes"] == [{"id": "process:proc_reused", "state": "gone"}]
    # A start time that cannot be read is not proof either.
    monkeypatch.setattr(type(registry), "_safe_host_start_time", staticmethod(lambda pid: None))
    sent = len(control_plane)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert len(control_plane) == sent + 1 and _running(control_plane[-1]) == ["process:proc_live"]


def test_an_old_control_plane_without_the_open_list_gets_one_request(db, control_plane, sleeper):
    registry_module.process_registry._running["proc_live"] = _live(sleeper)
    control_plane.open = None
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert len(control_plane) == 1 and _running(control_plane[0]) == ["process:proc_live"]


def test_two_spellings_of_one_home_are_one_source(db, control_plane, sleeper, tmp_path, monkeypatch):
    """Review of 07cb0793b8: a symlinked spelling of the home hashed to a second source, so the process both
    spellings reported running stayed running under the alias after the real spelling reported its exit."""
    real = tmp_path / "real-home"
    real.mkdir()
    alias = tmp_path / "alias-home"
    alias.symlink_to(real, target_is_directory=True)
    registry = registry_module.process_registry
    live = _live(sleeper)
    registry._running[live.id] = live
    fixtures.turn(db)

    def refresh(home, trigger):
        monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: home / "processes.json")
        so.refresh_outcome("chat", trigger, db=db)
        return control_plane[-1]

    by_real, by_alias = refresh(real, "turn_end"), refresh(alias, "manual")
    assert _running(by_real) == _running(by_alias) == ["process:proc_live"]
    assert by_real["process_source"] == by_alias["process_source"]
    live.exited, live.exit_code = True, 0
    del registry._running[live.id]
    registry._finished[live.id] = live
    settled = refresh(real, "notice")
    assert settled["process_source"] == by_alias["process_source"]
    assert [p["state"] for p in settled["processes"]] == ["succeeded"]


def test_a_checkpoint_only_reader_adds_what_runs_and_names_nothing_once_the_entry_is_gone(
        db, control_plane, sleeper, tmp_path, monkeypatch):
    """Seeing another backend's process in the checkpoint does not make this interpreter its supervisor: once
    the entry is gone it names nothing, and only the supervisor's report or a dead pid settles it."""
    checkpoint = tmp_path / "processes.json"
    entry = {"session_id": "proc_foreign", "parent_session_id": "chat", "pid": sleeper.pid,
             "host_start_time": registry_module.process_registry._safe_host_start_time(sleeper.pid),
             "pid_scope": "host", "command": "sleep 600"}
    checkpoint.write_text(json.dumps([entry]))
    monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: checkpoint)
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert _running(control_plane[-1]) == ["process:proc_foreign"]
    control_plane.open = [{"kind": "process", **control_plane[-1]["processes"][0]}]
    checkpoint.write_text("[]")
    sent = len(control_plane)
    so.refresh_outcome("chat", "manual", db=db)
    assert len(control_plane) == sent + 1 and control_plane[-1]["processes"] == []
    sleeper.kill()
    sleeper.wait()
    so.refresh_outcome("chat", "manual", db=db)
    assert control_plane[-1]["processes"] == [{"id": "process:proc_foreign", "state": "gone"}]


def test_a_dead_process_left_in_the_checkpoint_is_settled_by_proof(
        db, control_plane, sleeper, tmp_path, monkeypatch):
    """Review 6142503472 of 631d55821eb: the supervisor died, the process then exited unwatched and its valid
    checkpoint entry stayed. The reader must not turn that proven-dead entry into ``processes_error`` (which
    never reaches ``gone``): the outcome would wait forever. Ambiguous evidence stays an error."""
    checkpoint = tmp_path / "processes.json"
    birth = registry_module.process_registry._safe_host_start_time(sleeper.pid)
    entry = {"session_id": "proc_foreign", "parent_session_id": "chat", "pid": sleeper.pid,
             "host_start_time": birth, "pid_scope": "host", "command": "sleep 600"}
    checkpoint.write_text(json.dumps([entry]))
    monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: checkpoint)
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert _running(control_plane[-1]) == ["process:proc_foreign"]
    control_plane.open = [{"kind": "process", **control_plane[-1]["processes"][0]}]
    sleeper.kill()
    sleeper.wait()
    assert json.loads(checkpoint.read_text()) == [entry]  # nobody pruned it
    for trigger in ("manual", "turn_end"):
        sent = len(control_plane)
        so.refresh_outcome("chat", trigger, db=db)
        source = control_plane[sent]["process_source"]
        assert control_plane[sent:] == [
            {"trigger": trigger, "process_source": source, "processes": []},
            {"trigger": trigger, "process_source": source, "processes": [{"id": "process:proc_foreign", "state": "gone"}]}]
    # The local reducer keeps its conservative reading: an unwatched exit has no completion evidence.
    with pytest.raises(ValueError, match="missing completion evidence"):
        checkpoint_items(registry_module.process_registry, "chat", set())
    # Unknown birth is still unreadable, never a silent omission.
    checkpoint.write_text(json.dumps([{**entry, "host_start_time": None}]))
    so.refresh_outcome("chat", "manual", db=db)
    assert "processes" not in control_plane[-1] and control_plane[-1]["processes_error"].startswith("process_read_failed")


def test_an_unreadable_inventory_still_names_its_source(db, control_plane, sleeper, tmp_path, monkeypatch):
    checkpoint = tmp_path / "processes.json"
    monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: checkpoint)
    registry_module.process_registry._running["proc_live"] = _live(sleeper)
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


def test_other_owner_and_no_process_name_nothing(db, control_plane):
    registry_module.process_registry._running["proc_other"] = ProcessSession(
        id="proc_other", command="sleep 60", cwd="/", task_id="task", parent_session_id="other")
    fixtures.turn(db)
    so.refresh_outcome("chat", "turn_end", db=db)
    assert control_plane[-1]["processes"] == [] and set(control_plane[-1]) == {"trigger", "process_source", "processes"}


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


def test_aurora_primary_session_db_and_resumed_card_activity_fallback(control_plane, sleeper, monkeypatch, tmp_path):
    """Under real SessionDB(aurora_primary=True), refresh_outcome calls get_session and sends running process."""
    from hermes_state import SessionDB

    registry = registry_module.process_registry
    live = _live(sleeper, "proc_aurora")
    registry._running[live.id] = live
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(aurora_sessions, "get_session", lambda sid, **kw: {"id": sid, "parent_session_id": None})
    adb = SessionDB()
    try:
        assert getattr(adb, "_aurora_primary", False) is True
        so.refresh_outcome("chat", "turn_end", db=adb)
        assert _running(control_plane[-1]) == ["process:proc_aurora"]
        assert "processes_error" not in control_plane[-1]
    finally:
        adb.close()
