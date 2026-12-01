"""Client lifecycle contract. PostgreSQL atomicity is proved in the CP repository."""
from __future__ import annotations

import json
import sqlite3
import threading

import httpx
import pytest

from hermes_cli import aurora_sessions
from hermes_state import SessionDB
from tests.hermes_cli import test_aurora_sessions as session_tests
from tests.hermes_state import test_aurora_fidelity as fidelity_tests

fake_cp = session_tests.fake_cp
primary = fidelity_tests._primary_fixture


def test_end_and_cwd_are_single_atomic_requests(primary):
    db, cp = primary
    cp.requests.clear()
    db.end_session("fidelity", "compressed")
    db.end_session("fidelity", "late")
    assert all(m == "PATCH" and p.endswith("/lifecycle-state") for m, p, _ in cp.requests)
    assert db.get_session("fidelity")["end_reason"] == "compressed"
    first = db.update_session_cwd("fidelity", "/a", "main", "/repo")
    assert first == 1
    assert db.update_session_cwd("fidelity", "/a") == 2
    row = db.get_session("fidelity")
    assert (row["git_branch"], row["git_repo_root"]) == ("main", "/repo")
    assert db.update_session_cwd("fidelity", "/b") == 3
    row = db.get_session("fidelity")
    assert not row["git_branch"] and not row["git_repo_root"]
    assert db.update_session_cwd("fidelity", "/a") == 4
    assert not db.publish_session_git_metadata("fidelity", "/a", first, git_branch="stale")
    assert db.publish_session_git_metadata("fidelity", "/a", 4, git_branch="new")
    assert db.update_session_cwd("fidelity", "/a", replace_git_meta=True) == 5
    assert not db.get_session("fidelity")["git_branch"]


@pytest.mark.parametrize("op", ["end", "cwd", "git_metadata"])
def test_deleted_session_never_resurrects(primary, monkeypatch, op):
    db, cp = primary
    generation = db.update_session_cwd("fidelity", "/a")
    client = aurora_sessions._get_client()
    original = client.send

    def send(request, **kwargs):
        if request.method in ("PUT", "PATCH"):
            cp.sessions.pop("fidelity", None)
        return original(request, **kwargs)

    monkeypatch.setattr(client, "send", send)
    cp.requests.clear()
    if op == "end":
        db.end_session("fidelity", "done")
    elif op == "cwd":
        assert db.update_session_cwd("fidelity", "/b") is None
    else:
        assert not db.publish_session_git_metadata("fidelity", "/a", generation, git_branch="stale")
    assert db.get_session("fidelity") is None
    assert not [r for r in cp.requests if r[0] == "PUT"]


def test_two_instances_delegate_generation_and_fence_to_server(primary, monkeypatch):
    db, _cp = primary
    other = SessionDB(db.db_path)
    client = aurora_sessions._get_client()
    original = client.send
    entered, release = threading.Event(), threading.Event()
    results, errors = [], []

    def send(request, **kwargs):
        body = json.loads(request.content) if request.content else {}
        if body.get("operation") == "cwd" and body.get("cwd") == "/slow":
            # Prove no local SQLite write lock is held across remote requests.
            with sqlite3.connect(db._aurora_coord.path, timeout=0.1) as conn:
                conn.execute("BEGIN IMMEDIATE")
            entered.set()
            assert release.wait(5)
        return original(request, **kwargs)

    def slow():
        try:
            results.append(other.update_session_cwd("fidelity", "/slow"))
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(client, "send", send)
    thread = threading.Thread(target=slow)
    thread.start()
    try:
        assert entered.wait(5)
        assert db.update_session_cwd("fidelity", "/fast") == 1
        release.set()
        thread.join(5)
        assert not thread.is_alive() and not errors
        assert results == [2]
        assert not db.publish_session_git_metadata("fidelity", "/fast", 1, git_branch="late")
    finally:
        release.set()
        thread.join(5)
        other.close()


@pytest.mark.parametrize("status,body", [(404, {"detail": "old server"}), (503, {}), (200, {}), (200, {"updated": True, "session": None})])
def test_endpoint_failures_never_fallback_to_upsert(primary, monkeypatch, status, body):
    db, _cp = primary
    calls = []

    def send(request, **kwargs):
        calls.append(request.method)
        return httpx.Response(status, json=body, request=request)

    monkeypatch.setattr(aurora_sessions._get_client(), "send", send)
    error = aurora_sessions.AuroraRuntimeRefusal if status == 404 else aurora_sessions.AuroraSessionsError
    with pytest.raises(error):
        db.end_session("fidelity", "done")
    assert calls == ["PATCH"]
