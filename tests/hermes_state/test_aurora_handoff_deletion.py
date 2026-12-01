"""Deleting an Aurora session must also retire its durable handoff queue entry."""
from __future__ import annotations

import sqlite3

import httpx
import pytest

from hermes_cli import aurora_sessions
from hermes_state import SessionDB
from tests.hermes_cli.test_aurora_sessions import fake_cp
from tests.hermes_state import test_aurora_fidelity as fidelity_tests

primary = fidelity_tests._primary_fixture
_ = fake_cp


@pytest.mark.parametrize("operation", ["single", "bulk", "chain", "bulk_chain"])
def test_deleted_handoffs_are_retired_durably_and_healthy_pending_survives(primary, operation):
    db, cp = primary
    db.create_session("healthy", "telegram")
    deleted_ids = ["fidelity"]
    if operation in ("chain", "bulk_chain"):
        db.end_session("fidelity", "compression")
        db.create_session("continuation", "telegram", parent_session_id="fidelity")
        deleted_ids.append("continuation")
    elif operation == "bulk":
        db.create_session("second", "telegram")
        deleted_ids.append("second")
    for sid in [*deleted_ids, "healthy"]:
        assert db.request_handoff(sid, "discord")

    if operation == "single":
        assert db.delete_session("fidelity")
    elif operation == "bulk":
        assert db.delete_sessions(deleted_ids) == 2
    elif operation == "chain":
        assert db.delete_session("continuation", include_compression_chain=True)
    else:
        assert db.delete_sessions(["continuation"], include_compression_chain=True) == 1

    for sid in deleted_ids:
        assert sid not in cp.sessions
        assert db.get_handoff_state(sid)["state"] is None
    assert db.has_pending_handoffs()
    assert [r["id"] for r in db.list_pending_handoffs()] == ["healthy"]
    db.close()
    reopened = SessionDB(db.db_path)
    try:
        for sid in deleted_ids:
            assert reopened.get_handoff_state(sid)["state"] is None
        assert reopened.has_pending_handoffs()
        assert [r["id"] for r in reopened.list_pending_handoffs()] == ["healthy"]
        assert reopened.delete_session("healthy")
        assert not reopened.has_pending_handoffs()
        assert reopened.list_pending_handoffs() == []
    finally:
        reopened.close()
    reopened = SessionDB(db.db_path)
    try:
        assert not reopened.has_pending_handoffs()
        assert reopened.list_pending_handoffs() == []
    finally:
        reopened.close()


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("outcome", ["missing", "refused", "delete_missing", "error", "guarded"])
def test_unconfirmed_deletion_preserves_pending_handoffs(primary, monkeypatch, bulk, outcome):
    db, cp = primary
    assert db.request_handoff("fidelity", "telegram")
    if outcome == "missing":
        cp.sessions.pop("fidelity")
    elif outcome == "guarded":
        monkeypatch.setattr(db, "_aurora_guarded_ids", lambda ids: {"fidelity"})
    else:
        original = aurora_sessions._get_client().send

        def send(request, **kwargs):
            if request.method == "DELETE":
                status = 503 if outcome == "error" else (404 if outcome == "delete_missing" else 200)
                return httpx.Response(status, json={"deleted": False}, request=request)
            return original(request, **kwargs)

        monkeypatch.setattr(aurora_sessions._get_client(), "send", send)

    def delete():
        if bulk:
            return db.delete_sessions(["fidelity"], exclude_active_write_guards=True)
        return db.delete_session("fidelity", exclude_active_write_guards=True)

    if outcome == "error":
        with pytest.raises(aurora_sessions.AuroraSessionsError):
            delete()
    elif outcome == "guarded" and not bulk:
        from hermes_state_errors import SessionActiveWriteGuardError
        with pytest.raises(SessionActiveWriteGuardError):
            delete()
    else:
        assert not delete()
    assert db.get_handoff_state("fidelity")["state"] == "pending"
    assert db.has_pending_handoffs()


def test_delete_releases_coordination_transaction_during_http(primary, monkeypatch):
    db, _cp = primary
    assert db.request_handoff("fidelity", "telegram")
    client = aurora_sessions._get_client()
    original = client.send
    probed = []

    def send(request, **kwargs):
        with sqlite3.connect(db._aurora_coord.path, timeout=0.1) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        if request.method == "DELETE":
            # Cleanup follows, never precedes, the authoritative delete response.
            assert db.get_handoff_state("fidelity")["state"] == "pending"
            probed.append(request.method)
        return original(request, **kwargs)

    monkeypatch.setattr(client, "send", send)
    assert db.delete_session("fidelity")
    assert probed == ["DELETE"]
    assert not db.has_pending_handoffs()
