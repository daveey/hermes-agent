"""Public admission regressions from the exact-head review of PR 5351."""
import threading
from types import SimpleNamespace

import pytest

from tests.tui_gateway.test_prompt_submission_aurora import journal as journal  # noqa: PLC0414
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tests.tui_gateway.test_prompt_submission_identity import _submit
from tui_gateway import owner_forward, server


def test_refused_submit_republishes_settlement_suppressed_by_its_reservation(live, monkeypatch):
    sid, _, session, _, emitted = live
    assert _submit(sid, "A", "a")["result"]["status"] == "started"
    reserved = threading.Event()
    resume = threading.Event()
    admit = server._prompt_submit_admit
    replies = {}

    def paused_admit(rid, params):
        if params.get("submission_id") == "b":
            reserved.set()
            assert resume.wait(5)
        return admit(rid, params)

    monkeypatch.setattr(server, "_prompt_submit_admit", paused_admit)
    b = threading.Thread(target=lambda: replies.update(b=_submit(
        sid, "B", "b", truncate_before_user_ordinal=0)))
    b.start()
    try:
        assert reserved.wait(5)
        with session["history_lock"]:
            session["running"] = False
        server._submission_publish(sid, session)
        assert server._submission_snapshot(session) == {}, "B still suppresses authoritative absence"
    finally:
        resume.set()
        b.join(5)
    assert not b.is_alive()
    assert replies["b"]["error"]["code"] == 4029
    assert server._submission_snapshot(session) == {"pending_submissions": []}
    frames = [p["pending_submissions"] for event, _, p in emitted
              if event == "session.info" and isinstance(p, dict) and "pending_submissions" in p]
    assert frames[-1] == [], frames


@pytest.mark.parametrize("append_fails", [False, True])
def test_admission_journal_read_cannot_mistake_a_live_settlement_for_a_crash(live, monkeypatch, append_fails):
    sid, _, session, _, emitted = live
    settling = threading.Event()
    resume = threading.Event()
    transition = server._submission_transition
    replies = {}

    def paused_transition(context, identity, state, *args, **kwargs):
        if identity == "a" and state == "admitted":
            settling.set()
            assert resume.wait(5)
            if append_fails:
                return None
        return transition(context, identity, state, *args, **kwargs)

    monkeypatch.setattr(server, "_submission_transition", paused_transition)
    a = threading.Thread(target=lambda: replies.update(a=_submit(sid, "A", "a")))
    a.start()
    try:
        assert settling.wait(5)
        with session["history_lock"]:
            session["running"] = False
        # B reads A's durable reservation while A is settling, then genuinely refuses.
        refused = _submit(sid, "B", "b", truncate_before_user_ordinal=0)
        assert refused["error"]["code"] == 4029
    finally:
        resume.set()
        a.join(5)
    assert not a.is_alive()
    assert replies["a"]["result"]["status"] == "started"
    assert session.get("_submission_reconciliation_unknown") is False
    server._submission_publish(sid, session)
    assert server._submission_snapshot(session) == {"pending_submissions": []}
    frames = [p["pending_submissions"] for event, _, p in emitted
              if event == "session.info" and isinstance(p, dict) and "pending_submissions" in p]
    assert frames[-1] == [], frames
    # Loss of the live context must still fail closed, including a failed admitted append.
    session.pop("_submission_ledger")
    session.pop("_submission_reservations", None)
    assert _submit(sid, "A", "a")["error"]["code"] == 4009
    assert server._submission_snapshot(session) == {}


def test_concurrent_public_submits_cannot_publish_a_stale_retirement(live, monkeypatch):
    sid, _, session, _, emitted = live
    captured_a = threading.Event()
    release_a = threading.Event()
    publishing_b = threading.Event()
    emit = server._emit
    publish = server._submission_publish
    replies = {}

    def delayed_emit(event, target, payload=None):
        if event == "session.info" and isinstance(payload, dict):
            ids = [r["input_id"] for r in payload.get("pending_submissions", [])]
            if ids == ["a"]:
                captured_a.set()
                assert release_a.wait(5)
        return emit(event, target, payload)

    def observed_publish(target, context):
        if threading.current_thread().name == "submit-b":
            publishing_b.set()
        return publish(target, context)

    monkeypatch.setattr(server, "_emit", delayed_emit)
    monkeypatch.setattr(server, "_submission_publish", observed_publish)
    a = threading.Thread(target=lambda: replies.update(a=_submit(sid, "A", "a")))
    b = threading.Thread(name="submit-b", target=lambda: replies.update(b=_submit(sid, "B", "b", queued=True)))
    a.start()
    try:
        assert captured_a.wait(5)
        b.start()
        assert publishing_b.wait(5)
        # On the old handler B overtakes A. A serialized publisher instead waits here.
        b.join(0.5)
    finally:
        release_a.set()
        a.join(5)
        if b.ident is not None:
            b.join(5)
    assert not a.is_alive() and not b.is_alive()
    assert replies["a"]["result"]["status"] == "started"
    assert replies["b"]["result"]["status"] == "queued"
    server._submission_publish(sid, session)
    snapshots = [[r["input_id"] for r in payload["pending_submissions"]]
                 for event, _, payload in emitted if event == "session.info"
                 and isinstance(payload, dict) and "pending_submissions" in payload]
    assert snapshots == [["a"], ["a", "b"]], snapshots
    assert snapshots[-1] == [r["input_id"] for r in server._submission_snapshot(session)["pending_submissions"]]


@pytest.mark.parametrize("owner_text", [None, "normalized owner message"])
def test_identified_forwarding_retains_text_in_resume_snapshots(live, monkeypatch, tmp_path, owner_text):
    sid, key, session, _, emitted = live
    monkeypatch.setattr(server, "_ensure_active_session_slot",
                        lambda *_: SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY"))
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
    relays = []

    def owner(target, context, text, *, submission_id):
        relay = owner_forward._Relay(target, context, key, tmp_path, None, text, server._emit,
                                     submission_id=submission_id)
        relays.append(relay)
        relay._owner_state("owner-b", "queued")
        row = {"admission_id": "owner-b", "status": "queued"}
        if owner_text is not None:
            row["user"] = owner_text
        relay._pending({"payload": {"pending": [row]}}, "owner-b")
        return {"status": "queued", "admission_id": "owner-b"}

    monkeypatch.setattr(owner_forward, "forward_prompt", owner)
    assert _submit(sid, "\x1b[200~actual pending message\x1b[201~", "b")["result"]["status"] == "queued"
    expected = owner_text or "actual pending message"
    pending = server._submission_snapshot(session)["pending_submissions"]
    assert pending == [{"admission_id": "owner-b", "input_id": "b", "status": "queued", "user": expected}]
    # A reconnect has no composer queue; both resume and pushed frames supply the text.
    frames = [p["pending_submissions"] for event, _, p in emitted
              if event == "session.info" and isinstance(p, dict) and "pending_submissions" in p]
    assert frames[-1] == pending
    relays[-1]._owner_state("owner-b", "started")
    assert server._submission_snapshot(session)["pending_submissions"][0] == {**pending[0], "status": "started"}
    assert _submit(sid, "actual pending message", "b")["result"]["status"] == "queued"
    assert server._submission_snapshot(session)["pending_submissions"][0]["user"] == expected
    relays[-1]._owner_state("owner-b", "terminal")
    assert server._submission_snapshot(session) == {"pending_submissions": []}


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
