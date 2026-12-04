"""Consumed voice commands retain their identity without becoming agent prompts."""
from types import SimpleNamespace

import pytest

from tui_gateway import owner_forward, server
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tests.tui_gateway.test_prompt_submission_identity import _submit, _user_rows


def _cold(session):
    for key in list(session):
        if key.startswith("_submission_"):
            session.pop(key)
    session["running"] = False


def test_consumed_local_stop_replays_after_lost_ack_and_restart(live, monkeypatch):
    sid, key, session, db, _ = live
    voice = [True]

    def consume(text, target):
        assert target == sid
        if voice[0] and text == "stop":
            voice[0] = False
            return True
        return False

    monkeypatch.setattr(server, "_consume_typed_stop_phrase", consume)
    first = _submit(sid, "stop", "stop-id")
    assert first["result"] == {"voice_stopped": True}
    for cold in (False, True):
        if cold:
            _cold(session)
        replay = _submit(sid, "stop", "stop-id")
        assert replay["result"] == {"voice_stopped": True}, replay
        assert not session.get("running")
        assert not _user_rows(db, key, "stop")
    assert server._submission_record(session, "stop-id")["state"] == "consumed"


def test_forwarded_stop_settles_pending_and_replays_cold(live, monkeypatch):
    sid, key, session, db, _ = live
    refusal = SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY")
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: refusal)
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
    calls = []
    monkeypatch.setattr(owner_forward, "forward_prompt",
                        lambda *a, **k: calls.append(k["submission_id"]) or {"voice_stopped": True})
    first = _submit(sid, "stop", "owner-stop")
    assert first["result"] == {"voice_stopped": True}, first
    assert "_submission_forward_token" not in first
    assert not session.get("_submission_owner_unresolved"), session
    assert server._submission_record(session, "owner-stop")["state"] == "consumed"
    _cold(session)
    assert _submit(sid, "stop", "owner-stop")["result"].get("voice_stopped") is True
    assert calls == ["owner-stop"]
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: None)
    assert _submit(sid, "ordinary work", "ordinary-id")["result"]["status"] == "started"
    assert [r["input_id"] for r in server._submission_snapshot(session)["pending_submissions"]] == ["ordinary-id"]
    assert not _user_rows(db, key, "stop")


def test_unconfirmed_owner_stop_is_consumed_on_same_identity_replay(live, monkeypatch):
    sid, _, session, _, _ = live
    refusal = SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY")
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: refusal)
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
    calls = []

    def forward(*args, **kwargs):
        calls.append(kwargs["submission_id"])
        if len(calls) == 1:
            raise owner_forward.OwnerUnconfirmed("ACK lost")
        return {"voice_stopped": True}

    monkeypatch.setattr(owner_forward, "forward_prompt", forward)
    assert "error" in _submit(sid, "stop", "owner-stop")
    _cold(session)
    replay = _submit(sid, "stop", "owner-stop")
    assert replay["result"]["voice_stopped"] is True, replay
    assert not session.get("_submission_owner_unresolved")
    assert server._submission_snapshot(session) == {"pending_submissions": []}
    _cold(session)
    assert _submit(sid, "stop", "owner-stop")["result"]["voice_stopped"] is True
    assert calls == ["owner-stop", "owner-stop"]


@pytest.mark.parametrize("operation", ["lookup", "append"])
def test_consumed_stop_journal_fault_keeps_identity_fenced(live, monkeypatch, operation):
    sid, key, session, db, _ = live
    voice = [True]

    def consume(*_):
        enabled, voice[0] = voice[0], False
        return enabled

    monkeypatch.setattr(server, "_consume_typed_stop_phrase", consume)
    transition = server._submission_transition
    record = server._submission_record

    def fault_transition(*args, **kwargs):
        if args[2] == "consumed":
            return None
        return transition(*args, **kwargs)

    def fault_record(*args, **kwargs):
        return None if not voice[0] else record(*args, **kwargs)

    with monkeypatch.context() as broken:
        broken.setattr(server, "_submission_transition" if operation == "append" else "_submission_record",
                       fault_transition if operation == "append" else fault_record)
        assert "error" in _submit(sid, "stop", "stop-fault")
    for _ in range(2):
        _cold(session)
        assert "error" in _submit(sid, "stop", "stop-fault")
        assert not _user_rows(db, key, "stop")
        assert not session.get("running")


def test_late_consumed_owner_receipt_cannot_settle_successor_handoff(live, monkeypatch):
    sid, _, session, _, _ = live
    assert server._submission_replay("first", sid, session, "stop-race", {"text": "stop"}) is None
    server._submission_forward(session, "stop-race")
    advanced = []

    class AdvanceOnUnlock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            if not advanced:
                token = session["_submission_forward_tokens"]["stop-race"]
                successor = server._submission_transition(session, "stop-race", "forwarded", token)
                assert successor is not None
                advanced.append(successor["nonce"])
                session["_submission_forward_tokens"]["stop-race"] = successor["nonce"]

    monkeypatch.setattr(server, "_RESERVE_LOCK", AdvanceOnUnlock())
    monkeypatch.setattr(owner_forward, "forward_prompt", lambda *a, **k: {"voice_stopped": True})
    response = _submit(sid, "stop", "stop-race")
    assert "error" in response, response
    retained = server._submission_record(session, "stop-race")
    assert retained["state"] == "forwarded" and retained["nonce"] == advanced[0]
