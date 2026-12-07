"""Aurora journal adapter through the public handler (SQLite only for unrelated session setup).

The event wire is the frozen POST/GET contract implemented by CP prerequisite
pr5351-aurora-submission-event-append. Its PostgreSQL tests prove server-side deduplication;
these tests prove real Aurora repository decoding, admission ordering and fail-closed recovery.
"""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from persistence.aurora._base import Context
from persistence.aurora._messages import AuroraMessages
from persistence.core.context import ProfileScope
from persistence.core.errors import StoreUnavailable
from tests.tui_gateway.test_prompt_submission_identity import _submit, _user_rows
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tui_gateway import owner_forward, prompt_submissions, server


@pytest.fixture
def journal(live, monkeypatch, tmp_path):
    _sid, key, _session, db, _emitted = live
    rows, calls = [], []
    fault = {"operation": None}

    class Transport:
        def request(self, method, path, *, query=None, body=None, **kwargs):
            assert path == f"/v1/sessions/{key}/events"
            params = query if method == "GET" else body
            assert params["profile_name"] == "default"
            calls.append((method, params.copy()))
            if fault["operation"] == method:
                raise StoreUnavailable("journal fault")
            if method == "POST":
                # Frozen deployed CP AppendSubmissionEventRequest contract: unknown states
                # are rejected BEFORE any event is appended (HTTP 422 in production).
                assert body["metadata"]["state"] in (
                    "reserved", "admitted", "refused", "forwarded", "owner_terminal")
                assert body["event_kind"] == "prompt.submission"
                existing = next((r for r in rows if r["payload"]["dedupe_key"] == body["dedupe_key"]), None)
                if existing is None:
                    existing = {"id": len(rows) + 1, "session_id": key, "event_kind": body["event_kind"],
                                "payload": {**body["metadata"], "content": body["content"],
                                            "dedupe_key": body["dedupe_key"]}, "timestamp": 1.0}
                    rows.append(existing)
                if fault["operation"] == "lost_post_reply":
                    raise StoreUnavailable("committed, reply lost")
                return {"session_id": key, "event": existing}
            assert method == "GET"
            return {"session_id": key, "events": [r for r in rows if r["id"] > query["after_id"]][:query["limit"]]}

    transport = Transport()
    aurora = AuroraMessages(Context(transport, ProfileScope(profile_dir=tmp_path, name="default"), False))
    original = server._persistence_for

    class Messages:
        append_session_event = aurora.append_session_event
        session_events = aurora.session_events

        def __getattr__(self, name):
            return getattr(db.messages, name)

    class Store:
        messages = Messages()

        def __getattr__(self, name):
            return getattr(db, name)

    @contextmanager
    def persistence(handle):
        with original(handle):
            yield Store()

    monkeypatch.setattr(server, "_persistence_for", persistence)
    return SimpleNamespace(rows=rows, calls=calls, fault=fault, messages=aurora, transport=transport)


def test_identity_submission_works_with_actual_aurora_message_repository(live, journal):
    sid, key, session, db, _ = live
    first = _submit(sid, "Aurora once", "aurora-id")
    assert first.get("result", {}).get("status") == "started", first
    assert journal.rows[0]["payload"]["state"] == "reserved"
    session.pop("_submission_ledger", None)
    session["running"] = False
    assert _submit(sid, "Aurora once", "aurora-id")["error"]["code"] == 4009
    assert "pending_submissions" not in server._fallback_session_info(session)
    assert len(_user_rows(db, key, "Aurora once")) == 1


@pytest.mark.parametrize("operation", ["GET", "POST", "lost_post_reply"])
def test_aurora_journal_fault_never_dispatches_even_after_restart(live, journal, operation):
    sid, key, session, db, _ = live
    journal.fault["operation"] = operation
    assert "error" in _submit(sid, "fault", "aurora-id")
    assert not _user_rows(db, key, "fault")
    assert not session.get("running")
    session.pop("_submission_ledger", None)
    journal.fault["operation"] = None
    retry = _submit(sid, "fault", "aurora-id")
    if operation == "lost_post_reply":
        assert retry["error"]["code"] == 4009  # unknown reservation is not a safe redispatch
        assert not _user_rows(db, key, "fault")
    else:
        assert retry.get("result", {}).get("status") == "started", retry
        assert len(_user_rows(db, key, "fault")) == 1


@pytest.mark.parametrize("reply", [None, {}, {"session_id": "foreign", "events": []}, {"events": False}, {"events": [None]},
                                    {"events": [{"id": 1, "event_kind": "prompt.submission", "payload": {}}]}])
def test_malformed_aurora_lookup_cannot_mean_new_identity(live, journal, monkeypatch, reply):
    sid, key, session, db, _ = live
    original = journal.transport.request

    def malformed(method, *args, **kwargs):
        if method == "GET":
            return {"session_id": key, **reply} if isinstance(reply, dict) else reply
        return original(method, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(journal.transport, "request", malformed)
        assert "error" in _submit(sid, "malformed", "aurora-id")
        assert not journal.rows
        assert not _user_rows(db, key, "malformed")
    session.pop("_submission_ledger", None)
    assert _submit(sid, "malformed", "aurora-id")["result"]["status"] == "started"


@pytest.mark.parametrize("forwarded", [False, True])
def test_aurora_consumed_stop_replays_cold_and_allows_fresh_identity(live, journal, monkeypatch, forwarded):
    sid, key, session, db, _ = live
    calls = []
    if forwarded:
        monkeypatch.setattr(server, "_ensure_active_session_slot",
                            lambda *_: SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY"))
        monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
        monkeypatch.setattr(owner_forward, "forward_prompt",
                            lambda *a, **k: calls.append("forward") or {"voice_stopped": True})
    else:
        monkeypatch.setattr(server, "_consume_typed_stop_phrase",
                            lambda *_: calls.append("consume") or True)
    first = _submit(sid, "stop", "aurora-stop")
    assert first.get("result") == {"voice_stopped": True}, first
    assert journal.rows[-1]["payload"]["state"] == "admitted"
    assert journal.rows[-1]["payload"]["work"] == {"voice_stopped": True}
    for cold in (False, True):
        if cold:
            for name in list(session):
                if name.startswith("_submission_"):
                    session.pop(name)
            session["running"] = False
        replay = _submit(sid, "stop", "aurora-stop")
        assert replay.get("result") == {"voice_stopped": True}, replay
        assert not session.get("running")
        assert not _user_rows(db, key, "stop")
    assert len(calls) == 1
    assert prompt_submissions._submission_snapshot(session) == {"pending_submissions": []}
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: None)
    monkeypatch.setattr(server, "_consume_typed_stop_phrase", lambda *_: False)
    fresh = _submit(sid, "fresh work", "aurora-fresh")
    assert fresh.get("result", {}).get("status") == "started", fresh
    assert len(_user_rows(db, key, "fresh work")) == 1


def test_aurora_identity_is_reserved_before_forwarding(live, journal, monkeypatch):
    sid, _, session, _, _ = live
    monkeypatch.setattr(server, "_ensure_active_session_slot",
                        lambda *_: SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY"))
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)

    def forward(*args, **kwargs):
        assert [r["payload"]["state"] for r in journal.rows] == ["reserved", "forwarded"]
        return {"status": "queued", "admission_id": "owner-id"}

    monkeypatch.setattr(owner_forward, "forward_prompt", forward)
    assert _submit(sid, "owner work", "aurora-id")["result"]["status"] == "queued"
    assert session["_submission_owner_pending"]["aurora-id"]["status"] == "queued"


def test_brand_new_aurora_session_persists_row_before_journal_read(live, journal, monkeypatch):
    sid, key, _session, db, _ = live
    persisted = {"created": False}
    orig_ensure = server._ensure_session_db_row
    orig_request = journal.transport.request

    def ensure_row(sess):
        ok = orig_ensure(sess)
        if ok is not False:
            persisted["created"] = True
        return ok

    def request_requiring_row(method, *args, **kwargs):
        if method == "GET" and not persisted["created"]:
            # Aurora CP returns HTTP 404 for GET /v1/sessions/{id}/events until the row exists,
            # which Aurora transport maps to None and _validate_submission_page rejects.
            return None
        return orig_request(method, *args, **kwargs)

    monkeypatch.setattr(server, "_ensure_session_db_row", ensure_row)
    monkeypatch.setattr(journal.transport, "request", request_requiring_row)
    first = _submit(sid, "First prompt on new draft", "aurora-new-draft")
    assert first.get("result", {}).get("status") == "started", first
    assert persisted["created"] is True
    assert journal.rows[0]["payload"]["state"] == "reserved"
    assert len(_user_rows(db, key, "First prompt on new draft")) == 1


def test_aurora_submission_fails_closed_when_row_persist_fails(live, journal, monkeypatch):
    sid, key, session, db, _ = live
    monkeypatch.setattr(server, "_ensure_session_db_row", lambda _sess: False)
    res = _submit(sid, "Store down", "aurora-row-fail")
    assert res["error"]["code"] == 4009
    assert not journal.rows
    assert not _user_rows(db, key, "Store down")
    assert not session.get("running")
