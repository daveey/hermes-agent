"""Crash boundaries for durable prompt identity admission."""
import pytest

from types import SimpleNamespace

from tui_gateway import server, owner_forward
from tests.tui_gateway.test_prompt_submission_identity import _pending
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tests.tui_gateway.test_prompt_submission_identity import _submit, _user_rows


def test_crash_after_dispatch_before_receipt_cannot_dispatch_again(live, monkeypatch):
    sid, key, session, db, _ = live
    settle = server._submission_admitted
    observed = []
    monkeypatch.setattr(server, "_run_after_agent_ready",
                        lambda *_: observed.append(server._submission_journaled(session, "crash-id")))

    def crash(*args, **kwargs):
        raise RuntimeError("cold crash before receipt")

    monkeypatch.setattr(server, "_submission_admitted", crash)
    with pytest.raises(RuntimeError, match="cold crash"):
        _submit(sid, "crash boundary", "crash-id")
    session["_run_thread"].join(5)
    assert observed == [True], "the real dispatch must observe the durable reservation"
    monkeypatch.setattr(server, "_submission_admitted", settle)
    session.pop("_submission_ledger", None)
    session["running"] = False
    again = _submit(sid, "crash boundary", "crash-id")
    assert again.get("result", {}).get("status") != "started", again
    assert len(_user_rows(db, key, "crash boundary")) == 1


@pytest.mark.parametrize("owner_status", ["queued", "started"])
def test_forwarded_replay_consults_owner_and_preserves_pending(live, monkeypatch, owner_status):
    sid, key, session, db, emitted = live
    monkeypatch.setattr(server, "_ensure_active_session_slot",
                        lambda *_: SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY"))
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
    calls = []
    status = [owner_status]

    def forward(*args, **kwargs):
        calls.append(kwargs["submission_id"])
        return {"status": status[0], "admission_id": "owner-admission"}

    monkeypatch.setattr(owner_forward, "forward_prompt", forward)
    first = _submit(sid, "owner work", "owner-id")
    assert first["result"]["status"] == owner_status, first
    again = _submit(sid, "owner work", "owner-id")
    assert again["result"]["status"] == owner_status, again
    assert calls == ["owner-id", "owner-id"]
    assert _pending(emitted) == [{"admission_id": "owner-admission", "input_id": "owner-id",
                                  "status": owner_status, "user": ""}]
    assert not _user_rows(db, key, "owner work")
    # Local idle publication is not authoritative evidence that owner-held work ended.
    session["running"] = False
    server._submission_publish(sid, session)
    assert _pending(emitted)[0]["status"] == owner_status
    status[0] = "terminal"
    assert _submit(sid, "owner work", "owner-id")["result"]["status"] == "terminal"
    assert _pending(emitted) == []


@pytest.mark.parametrize("operation", ["lookup", "append"])
@pytest.mark.parametrize("failure", ["exception", "empty"])
def test_identity_store_failure_never_dispatches_and_retries_after_restart(live, monkeypatch, operation, failure):
    sid, key, session, db, _ = live
    dispatched = []
    monkeypatch.setattr(server, "_run_after_agent_ready", lambda *_: dispatched.append(True))
    method = "session_events" if operation == "lookup" else "append_session_event"
    messages_type = type(db.messages)
    original = getattr(messages_type, method)

    def fault(self, *args, **kwargs):
        kind = kwargs.get("event_kind") if operation == "lookup" else args[1]
        if kind == "prompt.submission":
            if failure == "exception":
                raise OSError("identity journal unavailable")
            return False if operation == "lookup" else None
        return original(self, *args, **kwargs)

    with monkeypatch.context() as broken:
        broken.setattr(messages_type, method, fault)
        for _ in range(2):
            response = _submit(sid, "fault guarded", "fault-id")
            assert "error" in response, response
            assert not dispatched
            assert not session.get("running")
            assert not _user_rows(db, key, "fault guarded")
            session.pop("_submission_ledger", None)
    session.pop("_submission_ledger", None)
    assert _submit(sid, "fault guarded", "fault-id")["result"]["status"] == "started"
    session.pop("_submission_ledger", None)
    session["running"] = False
    assert _submit(sid, "fault guarded", "fault-id")["error"]["code"] == 4009
    assert "pending_submissions" not in server._fallback_session_info(session)
    assert len(_user_rows(db, key, "fault guarded")) == 1


def test_owner_pending_snapshots_reconcile_without_dropping_other_owner_work(live):
    sid, key, session, _, emitted = live
    server._submission_ledger(session)
    server._submission_owner_pending(sid, session, "input-b", "admission-b", "queued")
    relay = owner_forward._Relay(sid, session, key, None, None, "work a", server._emit, "input-a")
    relay._pending({"payload": {"pending": [{"admission_id": "admission-a", "status": "started"}]}}, "admission-a")
    assert {r["input_id"]: r["status"] for r in _pending(emitted)} == {"input-a": "started", "input-b": "queued"}
    relay._pending({"payload": {"pending": []}}, "admission-a")
    # An empty snapshot may have been buffered before admission; it cannot retire accepted work.
    assert {r["input_id"] for r in _pending(emitted)} == {"input-a", "input-b"}
    relay._pending({"payload": {"pending": [{"admission_id": "admission-a", "status": "terminal"}]}}, "admission-a")
    assert _pending(emitted) == [{"admission_id": "admission-b", "input_id": "input-b", "status": "queued", "user": ""}]
    # A second replay relay may still carry an older snapshot; terminal cannot regress.
    relay._pending({"payload": {"pending": [{"admission_id": "admission-a", "status": "queued"}]}}, "admission-a")
    assert [r["input_id"] for r in _pending(emitted)] == ["input-b"]

