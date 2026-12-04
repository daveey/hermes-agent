"""Public admission regressions from the exact-head review of PR 5351."""
from types import SimpleNamespace

import pytest

from tests.tui_gateway.test_prompt_submission_aurora import journal as journal  # noqa: PLC0414
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tests.tui_gateway.test_prompt_submission_identity import _submit
from tui_gateway import owner_forward, server


def test_owner_replay_uses_the_original_normalized_payload(live, monkeypatch):
    sid, _, _, _, _ = live
    monkeypatch.setattr(server, "_ensure_active_session_slot",
                        lambda *_: SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY"))
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
    accepted = {}
    calls = []

    def owner(_sid, _session, text, *, submission_id):
        calls.append(text)
        if submission_id in accepted and accepted[submission_id] != text:
            raise owner_forward.OwnerRefused("admission payload conflict")
        accepted[submission_id] = text
        return {"status": "queued", "admission_id": "owner-admission"}

    monkeypatch.setattr(owner_forward, "forward_prompt", owner)
    wrapped = "\x1b[200~hello\x1b[201~"
    assert _submit(sid, wrapped, "normalized")["result"]["status"] == "queued"
    replay = _submit(sid, wrapped, "normalized")
    assert replay.get("result", {}).get("status") == "queued", replay
    assert calls == ["hello", "hello"]
    # A genuinely changed payload must still reach the owner's conflict check.
    assert "error" in _submit(sid, "different", "normalized")
    assert accepted == {"normalized": "hello"}


def test_evicted_completed_admissions_keep_live_reconciliation(live, monkeypatch):
    sid, key, session, _db, _ = live
    monkeypatch.setattr(server, "_MEMORY", 2)
    for n in range(4):
        assert _submit(sid, "normal", f"normal-{n}")["result"]["status"] == "started"
        session["running"] = False
        server._submission_publish(sid, session)
    assert list(session["_submission_ledger"]) == ["normal-2", "normal-3"]
    assert server._submission_snapshot(session) == {"pending_submissions": []}
    assert _submit(sid, "normal", "normal-0")["result"]["status"] == "terminal"
    assert len(session["_submission_ledger"]) == 2, "durable replays must not regrow the bounded cache"
    assert _submit(sid, "active", "active")["result"]["status"] == "started"
    assert [r["input_id"] for r in server._submission_snapshot(session)["pending_submissions"]] == ["active"]
    session["running"] = False
    # Foreign-context work must not be mistaken for completion in this live context.
    context = {"session_key": key, "history_lock": session["history_lock"]}
    assert server._submission_replay("foreign", sid, context, "normal-0")["error"]["code"] == 4009
    assert server._submission_snapshot(context) == {}
    # Losing the ledger represents a restart, and must invalidate its local custody evidence.
    session.pop("_submission_ledger")
    assert _submit(sid, "normal", "normal-0")["error"]["code"] == 4009
    assert server._submission_snapshot(session) == {}


@pytest.mark.parametrize("backend", ["sqlite", "aurora"])
@pytest.mark.parametrize("edge", ["reserved", "admitted"])
def test_client_identity_cannot_collide_with_transition_key(live, request, backend, edge):
    sid, key, session, db, _ = live
    messages = request.getfixturevalue("journal").messages if backend == "aurora" else db.messages
    assert _submit(sid, "original work", "original")["result"]["status"] == "started"
    rows = messages.session_events(key, event_kind="prompt.submission", limit=1000)
    collision = next(r.dedupe_key for r in rows if r.metadata["state"] == edge)
    assert server._submission_record(session, collision) == {}
    session["running"] = False
    response = _submit(sid, "distinct work", collision)
    assert response.get("result", {}).get("status") == "started", response
    assert _submit(sid, "distinct work", collision)["result"]["status"] == "started"
    # An older writer's raw identity/concatenated transition keys remain readable.
    messages.append_session_event(key, "prompt.submission", "",
                                  {"submission_id": "legacy", "state": "reserved", "nonce": "old"},
                                  dedupe_key="legacy")
    session["running"] = False
    assert _submit(sid, "legacy work", "legacy")["error"]["code"] == 4009
    messages.append_session_event(key, "prompt.submission", "",
                                  {"submission_id": "legacy", "state": "refused", "nonce": "old-refused"},
                                  dedupe_key="legacy:handoff:old")
    assert _submit(sid, "legacy work", "legacy")["result"]["status"] == "started"
