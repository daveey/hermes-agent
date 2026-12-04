"""``prompt.submit`` admits a Desktop prompt at most once per ``submission_id`` on the sidecar.

``hermes serve`` used to refuse ``submission_id`` (``4000``), so Desktop resent every prompt without
an identity and a retry after a lost ACK could run it twice. These drive the real handler over a real
store: a replayed identity answers its original admission (live, queued, and after the in-memory
ledger is gone), a refused admission stays retryable under the same identity, and the session's
pending admissions are published as ``pending_submissions``.
"""

import pytest

from persistence.conversation.messages import ConversationRequest, TranscriptView
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import conversation
from tui_gateway import server


@pytest.fixture
def live(monkeypatch, tmp_path):
    db = open_persistence(profile_scope(home=tmp_path))
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda _sid: None)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(server, "_register_session_cwd", lambda _session: None)
    # Admission only: the turn itself never runs, so ``running`` stays claimed like a live turn's.
    monkeypatch.setattr(server, "_start_agent_build", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_restart_completed_failed_agent_build", lambda *_a, **_k: True)
    monkeypatch.setattr(server, "_run_after_agent_ready", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "queue")
    emitted = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: emitted.append((event, sid, payload)) or True)
    resp = server.handle_request({"id": "c", "method": "session.create", "params": {"cols": 96, "source": "desktop"}})
    assert "result" in resp, resp
    sid, key = resp["result"]["session_id"], resp["result"]["stored_session_id"]
    try:
        yield sid, key, server._sessions[sid], db, emitted
    finally:
        server._sessions.pop(sid, None)
        db.close()


def _submit(sid, text, submission_id=None, rid="r", **extra):
    params = {"session_id": sid, "text": text, **extra}
    if submission_id is not None:
        params["submission_id"] = submission_id
    return server.handle_request({"id": rid, "method": "prompt.submit", "params": params})


def _user_rows(db, key, text):
    return [r for r in conversation(db, key, ConversationRequest(view=TranscriptView.ALL))
            if r["role"] == "user" and text in str(r["content"] or "")]


def _pending(emitted):
    frames = [p["pending_submissions"] for event, _sid, p in emitted
              if event == "session.info" and isinstance(p, dict) and "pending_submissions" in p]
    return frames[-1] if frames else None


def test_identity_submit_answers_a_canonical_receipt_and_a_replay_is_not_admitted_again(live):
    sid, key, session, db, emitted = live

    first = _submit(sid, "hello once", "sub-1")
    assert first["result"]["status"] == "started" and first["result"]["submission_id"] == "sub-1", first
    assert _pending(emitted) == [{"admission_id": "sub-1", "input_id": "sub-1", "status": "started", "user": ""}]

    # The ACK was lost; Desktop resends the same identity while the turn still runs.
    again = _submit(sid, "hello once", "sub-1", rid="r2")
    assert again["result"] == {"status": "started", "submission_id": "sub-1", "session_id": sid}, again
    assert len(_user_rows(db, key, "hello once")) == 1

    # The turn settled: the replay is the deduplicated terminal admission, and nothing is pending.
    with session["history_lock"]:
        session["running"] = False
    server._submission_publish(sid, session)
    assert _pending(emitted) == []
    assert _submit(sid, "hello once", "sub-1", rid="r3")["result"]["status"] == "terminal"
    assert len(_user_rows(db, key, "hello once")) == 1


def test_a_busy_identity_submit_is_queued_once_and_drains_as_the_turn_it_became(live):
    sid, key, session, db, emitted = live
    assert _submit(sid, "turn A", "sub-a")["result"]["status"] == "started"

    queued = _submit(sid, "follow-up B", "sub-b", rid="r2", queued=True)
    assert queued["result"]["status"] == "queued" and queued["result"]["submission_id"] == "sub-b", queued
    assert session["queued_prompt"]["submission_ids"] == ["sub-b"]
    assert _pending(emitted) == [
        {"admission_id": "sub-a", "input_id": "sub-a", "status": "started", "user": ""},
        {"admission_id": "sub-b", "input_id": "sub-b", "status": "queued", "user": "follow-up B"}]

    replay = _submit(sid, "follow-up B", "sub-b", rid="r3", queued=True)
    assert replay["result"]["status"] == "queued", replay
    assert session["queued_prompt"]["text"] == "follow-up B", "a replay must not merge a second copy"
    assert len(_user_rows(db, key, "follow-up B")) == 1


def test_the_drained_envelope_carries_its_admissions_into_the_started_turn(live, monkeypatch):
    sid, _key, session, _db, emitted = live
    assert _submit(sid, "turn A", "sub-a")["result"]["status"] == "started"
    assert _submit(sid, "follow-up B", "sub-b", rid="r2", queued=True)["result"]["status"] == "queued"
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *_a, **_k: None)
    with session["history_lock"]:
        session["running"] = False
    assert server._drain_queued_prompt("drain", sid, session) is True
    assert _pending(emitted) == [{"admission_id": "sub-b", "input_id": "sub-b", "status": "started", "user": ""}]
    assert _submit(sid, "follow-up B", "sub-b", rid="r3")["result"]["status"] == "started"


def test_the_durable_journal_answers_a_replay_after_the_sidecar_lost_its_memory(live):
    sid, key, session, db, _emitted = live
    assert _submit(sid, "survives restart", "sub-r")["result"]["status"] == "started"
    with session["history_lock"]:
        session["running"] = False
    session.pop("_submission_ledger")  # a restarted sidecar resumes the session without it

    replay = _submit(sid, "survives restart", "sub-r", rid="r2")
    assert replay["error"]["code"] == 4009, replay
    assert "pending_submissions" not in server._fallback_session_info(session)
    assert len(_user_rows(db, key, "survives restart")) == 1


def test_a_refused_admission_releases_its_identity_for_the_retry(live):
    sid, key, _session, db, _emitted = live
    # A truncation target without consent is refused before anything is admitted.
    refused = _submit(sid, "edited", "sub-e", truncate_before_user_ordinal=0)
    assert "error" in refused, refused
    admitted = _submit(sid, "edited", "sub-e", rid="r2")
    assert admitted["result"]["status"] == "started", admitted
    assert len(_user_rows(db, key, "edited")) == 1


def test_an_identity_being_admitted_answers_busy_instead_of_admitting_twice(live):
    sid, _key, session, _db, _emitted = live
    server._submission_ledger(session)["sub-x"] = "admitting"
    busy = _submit(sid, "racing", "sub-x")
    assert busy["error"]["code"] == 4009, busy
    assert not session.get("running")


def test_identityless_submits_keep_the_legacy_receipt_and_publish_nothing(live):
    sid, _key, _session, _db, emitted = live
    resp = _submit(sid, "old client")
    assert resp["result"]["status"] == "streaming" and "submission_id" not in resp["result"], resp
    assert _pending(emitted) is None
