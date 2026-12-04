"""A proven no-handoff refusal releases identity; a lost ACK never does."""
from types import SimpleNamespace

import asyncio
import pytest

from hermes_cli.gateway_client import GatewayRPCError

from tui_gateway import owner_forward, server
from tests.tui_gateway.test_prompt_submission_identity import _pending, _submit, _user_rows
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414


def test_owner_discovery_refusal_releases_identity_for_local_retry(live, monkeypatch):
    sid, key, session, db, _ = live
    slot = [SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY")]
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: slot[0])
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
    calls = []

    def absent(*args, **kwargs):
        calls.append(kwargs["submission_id"])
        raise owner_forward.OwnerNotRunning("owner absent")

    monkeypatch.setattr(owner_forward, "forward_prompt", absent)
    assert "error" in _submit(sid, "never sent", "retry-id")
    assert server._submission_record(session, "retry-id")["state"] == "refused"
    # Cold retry after the canonical slot is free must be eligible for local admission.
    session.pop("_submission_ledger", None)
    slot[0] = None
    retry = _submit(sid, "never sent", "retry-id")
    assert retry.get("result", {}).get("status") == "started", retry
    assert calls == ["retry-id"]
    assert len(_user_rows(db, key, "never sent")) == 1
    assert not session.get("_submission_owner_unresolved")


@pytest.mark.parametrize("reason", sorted(owner_forward._REFUSED_BEFORE_COMMIT))
def test_owner_precommit_refusal_releases_for_cold_retry(live, monkeypatch, reason):
    sid, key, session, db, _ = live
    slot = [SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY")]
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: slot[0])
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)

    class Client:
        async def rpc(self, *args, **kwargs):
            raise GatewayRPCError("display refusal", data={"reason": reason})

    def refused(*args, **kwargs):
        relay = owner_forward._Relay(sid, session, key, None, None, "work", server._emit, kwargs["submission_id"])
        return asyncio.run(relay._submit(Client(), key))

    monkeypatch.setattr(owner_forward, "forward_prompt", refused)
    assert "error" in _submit(sid, "work", "refused-id")
    session.pop("_submission_ledger", None)
    slot[0] = None
    retry = _submit(sid, "work", "refused-id")
    assert retry.get("result", {}).get("status") == "started", retry
    assert len(_user_rows(db, key, "work")) == 1


@pytest.mark.parametrize("fault", ["lost_ack", "internal", "storage_unavailable", "not_a_typed_refusal"])
def test_uncertain_owner_outcome_keeps_durable_fence(live, monkeypatch, fault):
    sid, key, session, db, _ = live
    slot = [SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY")]
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: slot[0])
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
    calls = []

    class Client:
        async def rpc(self, *args, **kwargs):
            if fault == "lost_ack":
                raise ConnectionError("lost after owner commit")
            if fault == "not_a_typed_refusal":
                raise RuntimeError("queue_full")
            raise GatewayRPCError(fault)

    def uncertain(*args, **kwargs):
        calls.append(kwargs["submission_id"])
        relay = owner_forward._Relay(sid, session, key, None, None, "work", server._emit, kwargs["submission_id"])
        return asyncio.run(relay._submit(Client(), key))

    monkeypatch.setattr(owner_forward, "forward_prompt", uncertain)
    assert "error" in _submit(sid, "work", "uncertain-id")
    assert server._submission_record(session, "uncertain-id")["state"] == "forwarded"
    session.pop("_submission_ledger", None)
    slot[0] = None
    assert "error" in _submit(sid, "work", "uncertain-id")
    assert calls == ["uncertain-id", "uncertain-id"]
    assert not _user_rows(db, key, "work")
    assert session["_submission_owner_unresolved"] == {"uncertain-id"}


def test_refused_forward_does_not_suppress_unrelated_pending(live, monkeypatch):
    sid, _, session, _, emitted = live
    slot = [SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY")]
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: slot[0])
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)

    def absent(*args, **kwargs):
        raise owner_forward.OwnerNotRunning("owner absent")

    monkeypatch.setattr(owner_forward, "forward_prompt", absent)
    assert "error" in _submit(sid, "refused", "refused-id")
    slot[0] = None
    assert _submit(sid, "local", "local-id")["result"]["status"] == "started"
    assert _pending(emitted) == [{"admission_id": "local-id", "input_id": "local-id",
                                  "status": "started", "user": ""}]
    assert not session.get("_submission_owner_unresolved")
