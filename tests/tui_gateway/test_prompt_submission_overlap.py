"""A per-request refusal cannot release another request's owner admission."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from hermes_cli.gateway_client import GatewayRPCError
from tui_gateway import owner_forward, server
from tests.tui_gateway.test_prompt_submission_identity import _submit, _user_rows
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414


@pytest.mark.parametrize("observe_before_refusal", [True, False])
def test_overlapping_forward_refusal_keeps_owner_custody(live, monkeypatch, observe_before_refusal):
    sid, key, session, db, _ = live
    slot = [SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY")]
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: slot[0])
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
    first_dial, owner_committed, refuse, observe = (threading.Event() for _ in range(4))
    results, errors, calls = {}, [], []

    class Client:
        async def rpc(self, *args, **kwargs):
            raise GatewayRPCError("draining before THIS request committed", data={"reason": "runtime_draining"})

    def forward(*args, **kwargs):
        identity = kwargs["submission_id"]
        calls.append(identity)
        if len(calls) == 1:
            first_dial.set()
            assert refuse.wait(10)
            relay = owner_forward._Relay(sid, session, key, None, None, "work", server._emit, identity)
            return asyncio.run(relay._submit(Client(), key))
        owner_committed.set()
        assert observe.wait(10)
        server._submission_owner_pending(sid, session, identity, "owner-admission", "started")
        return {"admission_id": "owner-admission", "status": "started"}

    monkeypatch.setattr(owner_forward, "forward_prompt", forward)

    def submit(name):
        try:
            results[name] = _submit(sid, "work", "overlap-id", rid=name)
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=submit, args=("first",))
    replay = threading.Thread(target=submit, args=("replay",))
    first.start()
    try:
        assert first_dial.wait(10)
        replay.start()
        assert owner_committed.wait(10)
        if observe_before_refusal:
            observe.set()
            replay.join(10)
            assert not replay.is_alive()
        refuse.set()
        first.join(10)
        assert not first.is_alive()
        if not observe_before_refusal:
            # Owner acceptance already happened, even though no receipt has reached this sidecar.
            assert server._submission_record(session, "overlap-id")["state"] == "forwarded"
        observe.set()
    finally:
        refuse.set()
        observe.set()
        first.join(10)
        if replay.ident is not None:
            replay.join(10)
    assert not first.is_alive() and not replay.is_alive()
    assert not errors, errors
    assert "error" in results["first"], results
    assert results["replay"]["result"]["status"] == "started", results
    assert server._submission_record(session, "overlap-id")["state"] == "forwarded"
    session.pop("_submission_ledger", None)
    slot[0] = None
    retry = _submit(sid, "work", "overlap-id", rid="cold")
    assert retry["result"].get("forwarded") is True, retry
    assert len(calls) == 3
    assert not _user_rows(db, key, "work")


def test_stale_release_read_cannot_overwrite_another_process_replay_fence(live, monkeypatch):
    # Two sidecars do not share _RESERVE_LOCK. Inject the other process's durable append
    # between this invocation's journal read and release append, using the real store.
    _, _, session, _, _ = live
    assert server._submission_replay("first", "sid", session, "cross-process", {"text": "work"}) is None
    token = server._submission_forward(session, "cross-process")
    read = server._submission_record
    competitor = []

    def stale_read(session, identity):
        original = read(session, identity)
        competitor.append(server._submission_transition(session, identity, "forwarded", original["nonce"]))
        return original

    with monkeypatch.context() as other_process:
        other_process.setattr(server, "_submission_record", stale_read)
        server._submission_release(session, "cross-process", refused_forward=True, forward_token=token)
    assert competitor[0] is not None
    assert read(session, "cross-process")["nonce"] == competitor[0]["nonce"]
    assert read(session, "cross-process")["state"] == "forwarded"


def test_a_refusal_winning_the_durable_edge_prevents_stale_replay(live):
    _, _, session, _, _ = live
    assert server._submission_replay("first", "sid", session, "refusal-wins", {"text": "work"}) is None
    token = server._submission_forward(session, "refusal-wins")
    server._submission_release(session, "refusal-wins", refused_forward=True, forward_token=token)
    assert server._submission_transition(session, "refusal-wins", "forwarded", token) is None
    assert server._submission_record(session, "refusal-wins")["state"] == "refused"


def test_owner_replay_reservation_failure_prevents_network_handoff(live, monkeypatch):
    sid, _, session, _, _ = live
    assert server._submission_replay("first", sid, session, "append-fault", {"text": "work"}) is None
    server._submission_forward(session, "append-fault")
    calls = []
    monkeypatch.setattr(owner_forward, "forward_prompt", lambda *a, **k: calls.append(k))
    with monkeypatch.context() as outage:
        outage.setattr(server, "_submission_transition", lambda *a, **k: None)
        response = _submit(sid, "work", "append-fault")
    assert response["error"]["code"] == 4009
    assert not calls
    assert server._submission_record(session, "append-fault")["state"] == "forwarded"


def test_unreadable_release_custody_keeps_forwarded_identity(live, monkeypatch):
    sid, _, session, _, _ = live
    assert server._submission_replay("first", sid, session, "read-fault", {"text": "work"}) is None
    token = server._submission_forward(session, "read-fault")
    with monkeypatch.context() as outage:
        outage.setattr(server, "_submission_record", lambda *a: None)
        server._submission_release(session, "read-fault", refused_forward=True, forward_token=token)
    assert server._submission_record(session, "read-fault")["state"] == "forwarded"
