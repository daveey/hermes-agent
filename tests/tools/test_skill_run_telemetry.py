"""Run-scoped skill evidence through real skill_view and forced preloads."""
import hashlib
import json
import os

import pytest

from tests._fixtures.kanban_sqlite import kanban_db as kb
from tests._fixtures.kanban_sqlite.kanban_db_connect import connect
from tools import skills_tool
from tools.skills_guard import content_hash


@pytest.fixture
def worker(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    from hermes_cli import control_plane
    monkeypatch.setattr(control_plane, "configured_url", lambda **kw: "")
    kb.init_db()
    conn = connect()
    tid = kb.create_task(conn, title="skill evidence", assignee="test-worker")
    task = kb.claim_task(conn, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(task.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", task.claim_lock)
    dirs = []
    for name in ("alpha", "beta"):
        directory = home / "skills" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: A fixture.\n---\nUse {name}.\n")
        (directory / "references").mkdir()
        (directory / "references" / "detail.md").write_text("A supporting file.")
        dirs.append(directory)
    yield conn, task, dirs
    conn.close()


def test_views_and_preloads_without_cp_do_not_annotate_retired_local_runs(worker):
    conn, task, _dirs = worker
    assert json.loads(skills_tool.skill_view("alpha", preprocess=False))["success"]
    from agent.skill_commands import build_preloaded_skills_prompt
    assert build_preloaded_skills_prompt(["beta"])[1] == ["beta"]
    assert json.loads(skills_tool.skill_view("alpha", file_path="references/detail.md"))["success"]
    run = kb.get_run(conn, task.current_run_id)
    assert not (run.metadata or {}).get("skills_used")
    assert not (run.metadata or {}).get("held_out")


def test_versions_failures_and_foreign_contexts(worker, monkeypatch):
    conn, task, dirs = worker
    assert json.loads(skills_tool.skill_view("alpha", preprocess=False))["success"]
    (dirs[0] / "references" / "detail.md").write_text("Changed supporting bytes.")
    assert json.loads(skills_tool.skill_view("alpha", preprocess=False))["success"]
    from agent.delegation_context import delegated_child_context, non_dispatcher_owned_context
    with delegated_child_context():
        skills_tool.skill_view("beta", preprocess=False)
    with non_dispatcher_owned_context():
        skills_tool.skill_view("beta", preprocess=False)
    assert not json.loads(skills_tool.skill_view("missing"))["success"]
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(task.current_run_id + 1))
    skills_tool.skill_view("beta", preprocess=False)
    assert not (kb.get_run(conn, task.current_run_id).metadata or {}).get("skills_used")



def test_split_stability_and_distribution():
    from tools.skill_run_fields import held_out_for_card
    identifiers = [f"card-{i}" for i in range(10000)]
    expected = [int(hashlib.sha256(t.encode()).hexdigest()[:8], 16) % 10 < 3 for t in identifiers]
    assert [held_out_for_card(t) for t in identifiers] == expected
    assert 2800 < sum(expected) < 3200


def test_cp_skill_load_sends_exact_lease_and_versions(worker, monkeypatch):
    _, _task, dirs = worker
    from hermes_cli import control_plane
    requests = []
    monkeypatch.setattr(control_plane, "configured_url", lambda **kw: "http://127.0.0.1:1")
    monkeypatch.setattr(control_plane.ControlPlaneClient, "request", lambda self, method, path, **kw: requests.append((method, path, kw["body"])))
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", "11111111-1111-4111-8111-111111111111")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", "22222222-2222-4222-8222-222222222222")
    skills_tool.skill_view("alpha", preprocess=False)
    skills_tool.skill_view("beta", preprocess=False)
    assert requests == [("POST", "/v1/leases/11111111-1111-4111-8111-111111111111/skills", {
        "lease_token": os.environ["HERMES_CONTROL_PLANE_LEASE_TOKEN"],
        "skills_used": [{"name": d.name, "content_hash": content_hash(d)}],
    }) for d in dirs]
    monkeypatch.delenv("HERMES_CONTROL_PLANE_LEASE_TOKEN")
    skills_tool.skill_view("alpha", preprocess=False)
    assert len(requests) == 2


def test_cp_failure_is_best_effort(worker, monkeypatch):
    from hermes_cli import control_plane
    monkeypatch.setattr(control_plane, "configured_url", lambda **kw: "http://127.0.0.1:1")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", "11111111-1111-4111-8111-111111111111")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_LEASE_TOKEN", "22222222-2222-4222-8222-222222222222")
    def refused(*args, **kw):
        raise control_plane.ControlPlaneError("offline")
    monkeypatch.setattr(control_plane.ControlPlaneClient, "request", refused)
    assert json.loads(skills_tool.skill_view("alpha", preprocess=False))["success"]


from tests._fixtures import kanban_sqlite as kanban_oracle
local_kanban_oracle = kanban_oracle.local_kanban_oracle
