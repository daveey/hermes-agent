"""Receipt races and cold forwarded-state reconciliation."""
from types import SimpleNamespace

from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tests.tui_gateway.test_prompt_submission_identity import _pending, _submit
from tui_gateway import owner_forward, server


def test_late_receipt_cannot_overwrite_the_successor_turn_identity(live, monkeypatch):
    sid, _, _session, _, emitted = live
    settle = server._submission_admitted

    def delayed(sid, session, identity, response, **kwargs):
        if identity == "old":
            session["running"] = False
            server._submission_publish(sid, session)
            assert _submit(sid, "new turn", "new")["result"]["status"] == "started"
        return settle(sid, session, identity, response, **kwargs)

    monkeypatch.setattr(server, "_submission_admitted", delayed)
    assert _submit(sid, "old turn", "old")["result"]["status"] == "started"
    assert _submit(sid, "new turn", "new")["result"]["status"] == "started"
    assert [r["input_id"] for r in _pending(emitted)] == ["new"]
    assert _submit(sid, "old turn", "old")["result"]["status"] == "terminal"


def test_cold_forwarded_reconciliation_never_publishes_partial_absence(live, monkeypatch):
    sid, _, session, _, emitted = live
    monkeypatch.setattr(server, "_ensure_active_session_slot",
                        lambda *_: SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY"))
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
    calls = []

    def forward(*args, **kwargs):
        identity = kwargs["submission_id"]
        calls.append(identity)
        return {"status": "queued", "admission_id": "owner-" + identity}

    monkeypatch.setattr(owner_forward, "forward_prompt", forward)
    assert _submit(sid, "one", "one")["result"]["status"] == "queued"
    assert _submit(sid, "two", "two")["result"]["status"] == "queued"
    for key in list(session):
        if key.startswith("_submission_"):
            session.pop(key)
    emitted.clear()
    # The old owner remains authoritative even if its active-slot hint disappears locally.
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: None)

    def unavailable(*args, **kwargs):
        raise OSError("owner offline")

    with monkeypatch.context() as offline:
        offline.setattr(owner_forward, "forward_prompt", unavailable)
        assert "error" in _submit(sid, "one", "one")
        server._submission_publish(sid, session)
        assert _pending(emitted) is None, "unknown owner state must not publish authoritative absence"
    assert _submit(sid, "one", "one")["result"]["status"] == "queued"
    assert _pending(emitted) is None, "one answered identity cannot retire the unresolved second identity"
    assert _submit(sid, "two", "two")["result"]["status"] == "queued"
    assert {r["input_id"] for r in _pending(emitted)} == {"one", "two"}
    assert calls == ["one", "two", "one", "two"]
