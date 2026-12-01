"""Runtime-mutation delete must retire the deleted sessions' durable Aurora handoffs."""
from __future__ import annotations

import httpx
import pytest

from hermes_cli import aurora_sessions
from hermes_state import SessionDB
from hermes_state_runtime import RuntimeStoreError, begin_runtime_epoch, mutate_runtime_session
from tests.hermes_cli.test_aurora_sessions import fake_cp
from tests.hermes_state import test_aurora_fidelity as fidelity_tests

primary = fidelity_tests._primary_fixture
_ = fake_cp


def _delete(db, epoch, sid, request_id="delete-1", **overrides):
    row = db.get_session(sid)
    kwargs = dict(
        epoch=epoch,
        principal_id="review",
        session_id=sid,
        request_id=request_id,
        expected_revision=row["runtime_revision"],
        expected_generation=row["runtime_generation"] or 0,
        operation="delete",
        payload={},
    )
    kwargs.update(overrides)
    return mutate_runtime_session(db, **kwargs)


def _reopened_pending(db):
    db.close()
    reopened = SessionDB(db.db_path)
    try:
        return reopened.has_pending_handoffs(), [r["id"] for r in reopened.list_pending_handoffs()], {
            sid: reopened.get_handoff_state(sid)["state"]
            for sid in ("fidelity", "other", "child", "failed-other")
        }
    finally:
        reopened.close()


def test_runtime_delete_retires_handoff_durably_and_preserves_unrelated(primary):
    db, cp = primary
    epoch = begin_runtime_epoch(db, instance_id="review")
    db.create_session("other", "telegram")
    db.create_session("failed-other", "telegram")
    for sid in ("fidelity", "other", "failed-other"):
        assert db.request_handoff(sid, "discord")
    assert db.claim_handoff("failed-other")
    assert db.fail_handoff("failed-other", "boom")

    result = _delete(db, epoch, "fidelity")

    assert result["deleted"] is True
    assert "fidelity" not in cp.sessions
    assert db.get_session("fidelity") is None
    assert db.get_handoff_state("fidelity")["state"] is None
    assert [r["id"] for r in db.list_pending_handoffs()] == ["other"]
    has_pending, pending_ids, states = _reopened_pending(db)
    assert has_pending is True
    assert pending_ids == ["other"]
    assert states == {"fidelity": None, "other": "pending", "child": None, "failed-other": "failed"}


def test_runtime_delete_of_last_pending_handoff_clears_idle_gate_after_reopen(primary):
    db, _cp = primary
    epoch = begin_runtime_epoch(db, instance_id="review")
    assert db.request_handoff("fidelity", "telegram")
    assert db.has_pending_handoffs()

    assert _delete(db, epoch, "fidelity")["deleted"] is True

    assert not db.has_pending_handoffs()
    has_pending, pending_ids, _states = _reopened_pending(db)
    assert has_pending is False
    assert pending_ids == []


def test_runtime_delete_retires_every_confirmed_deleted_id(primary, monkeypatch):
    db, cp = primary
    epoch = begin_runtime_epoch(db, instance_id="review")
    db.create_session("child", "telegram")
    db.create_session("other", "telegram")
    for sid in ("fidelity", "child", "other"):
        assert db.request_handoff(sid, "discord")

    client = aurora_sessions._get_client()
    original = client.send

    def send(request, **kwargs):
        if request.method == "POST" and request.url.path.endswith("/mutate"):
            cp.sessions.pop("child", None)
        return original(request, **kwargs)

    monkeypatch.setattr(client, "send", send)
    real_post = client.post

    def post(url, **kwargs):
        resp = real_post(url, **kwargs)
        if url.endswith("/mutate"):
            body = resp.json()
            body["deleted_ids"] = ["fidelity", "child"]
            return httpx.Response(200, json=body, request=resp.request)
        return resp

    monkeypatch.setattr(client, "post", post)
    assert _delete(db, epoch, "fidelity")["deleted_ids"] == ["fidelity", "child"]

    assert db.get_handoff_state("fidelity")["state"] is None
    assert db.get_handoff_state("child")["state"] is None
    assert [r["id"] for r in db.list_pending_handoffs()] == ["other"]
    has_pending, pending_ids, states = _reopened_pending(db)
    assert has_pending is True
    assert pending_ids == ["other"]
    assert states["fidelity"] is None and states["child"] is None and states["other"] == "pending"


@pytest.mark.parametrize("outcome", ["revision_conflict", "stale_generation", "http_error", "not_deleted"])
def test_runtime_delete_without_confirmation_preserves_pending_handoff(primary, monkeypatch, outcome):
    db, cp = primary
    epoch = begin_runtime_epoch(db, instance_id="review")
    assert db.request_handoff("fidelity", "telegram")
    overrides = {}
    if outcome == "revision_conflict":
        overrides["expected_revision"] = db.get_session("fidelity")["runtime_revision"] + 1
    elif outcome == "stale_generation":
        overrides["expected_generation"] = (db.get_session("fidelity")["runtime_generation"] or 0) + 1
    else:
        client = aurora_sessions._get_client()
        real_post = client.post

        def post(url, **kwargs):
            if not url.endswith("/mutate"):
                return real_post(url, **kwargs)
            request = httpx.Request("POST", "http://127.0.0.1:8780" + url)
            if outcome == "http_error":
                return httpx.Response(503, json={"detail": "down"}, request=request)
            return httpx.Response(200, json={"deleted": False, "deleted_ids": ["fidelity"]}, request=request)

        monkeypatch.setattr(client, "post", post)

    if outcome == "http_error":
        with pytest.raises(aurora_sessions.AuroraSessionsError):
            _delete(db, epoch, "fidelity", **overrides)
    elif outcome == "not_deleted":
        assert _delete(db, epoch, "fidelity", **overrides)["deleted"] is False
    else:
        with pytest.raises(RuntimeStoreError):
            _delete(db, epoch, "fidelity", **overrides)

    assert "fidelity" in cp.sessions
    assert db.get_handoff_state("fidelity")["state"] == "pending"
    assert db.has_pending_handoffs()
    has_pending, pending_ids, states = _reopened_pending(db)
    assert has_pending is True
    assert pending_ids == ["fidelity"]
    assert states["fidelity"] == "pending"


def test_non_delete_runtime_mutation_preserves_pending_handoff(primary):
    db, _cp = primary
    epoch = begin_runtime_epoch(db, instance_id="review")
    assert db.request_handoff("fidelity", "telegram")
    row = db.get_session("fidelity")
    mutate_runtime_session(
        db, epoch=epoch, principal_id="review", session_id="fidelity", request_id="rename-1",
        expected_revision=row["runtime_revision"], operation="rename", payload={"title": "kept"},
    )
    assert db.get_handoff_state("fidelity")["state"] == "pending"
    has_pending, pending_ids, _states = _reopened_pending(db)
    assert has_pending is True
    assert pending_ids == ["fidelity"]
