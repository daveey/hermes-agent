"""Queue removal transfers admission custody before off-lock dispatch selection."""

import threading

import pytest

from tests.tui_gateway.test_prompt_submission_identity import _submit
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414 -- pytest fixture reexport
from tui_gateway import server


@pytest.mark.parametrize("observation", ["replay", "snapshot"])
def test_draining_identity_remains_pending_before_dispatch(live, monkeypatch, observation):
    sid, _key, session, _db, _emitted = live
    assert _submit(sid, "turn A", "sub-a")["result"]["status"] == "started"
    assert _submit(sid, "follow-up B", "sub-b", queued=True)["result"]["status"] == "queued"
    with session["history_lock"]:
        session["running"] = False
    observed = []
    dispatched = []

    def select_dispatch(_session):
        assert session.get("queued_prompt") is None
        if observation == "replay":
            observed.append(_submit(sid, "follow-up B", "sub-b")["result"]["status"])
        else:
            observed.append(server._fallback_session_info(session)["pending_submissions"])
        return False

    monkeypatch.setattr(server, "_session_uses_compute_host", select_dispatch)
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *_a, **_k: dispatched.append(_a[3]))
    assert server._drain_queued_prompt("drain", sid, session) is True
    assert dispatched == ["follow-up B"]
    expected = "started" if observation == "replay" else [
        {"admission_id": "sub-b", "input_id": "sub-b", "status": "started", "user": ""}]
    assert observed == [expected]


def test_cancelled_drain_requeues_merged_identities_before_retry(live, monkeypatch):
    sid, _key, session, _db, _emitted = live
    assert _submit(sid, "turn A", "sub-a")["result"]["status"] == "started"
    for identity, text in [("sub-b", "follow-up B"), ("sub-c", "follow-up C")]:
        assert _submit(sid, text, identity, queued=True)["result"]["status"] == "queued"
    assert session["queued_prompt"]["submission_ids"] == ["sub-b", "sub-c"]
    with session["history_lock"]:
        session["running"] = False
    dispatched = []

    def cancel_claim(_session):
        with session["history_lock"]:
            session["_queued_prompt_generation"] = 1
        return False

    monkeypatch.setattr(server, "_session_uses_compute_host", cancel_claim)
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *_a, **_k: dispatched.append(_a[3]))
    assert server._drain_queued_prompt("cancelled", sid, session) is True
    assert dispatched == []
    assert session["running"] is False
    assert session["queued_prompt"]["submission_ids"] == ["sub-b", "sub-c"]
    assert [row["input_id"] for row in server._fallback_session_info(session)["pending_submissions"]] == [
        "sub-b", "sub-c"]
    for identity in ["sub-b", "sub-c"]:
        assert _submit(sid, "unused replay", identity)["result"]["status"] == "queued"

    monkeypatch.setattr(server, "_session_uses_compute_host", lambda _session: False)
    assert server._drain_queued_prompt("retry", sid, session) is True
    assert dispatched == ["follow-up B\n\nfollow-up C"]
    pending = server._fallback_session_info(session)["pending_submissions"]
    assert [(row["input_id"], row["status"]) for row in pending] == [
        ("sub-b", "started"), ("sub-c", "started")]


def test_replay_waits_for_in_progress_queue_custody_transfer(live, monkeypatch):
    sid, _key, session, _db, _emitted = live
    assert _submit(sid, "turn A", "sub-a")["result"]["status"] == "started"
    assert _submit(sid, "follow-up B", "sub-b", queued=True)["result"]["status"] == "queued"
    session["running"] = False
    lock = session["history_lock"]
    reached = threading.Event()
    attempted = threading.Event()
    replies = []
    workers = []

    class ObservedLock:
        def __enter__(self):
            if threading.current_thread().name == "submission-replay-observer":
                attempted.set()
                reached.set()
            lock.acquire()
            return self

        def __exit__(self, *_args):
            lock.release()

    session["history_lock"] = ObservedLock()
    set_queue = server._ac_set_queue

    def replay():
        try:
            replies.append(_submit(sid, "follow-up B", "sub-b"))
        finally:
            reached.set()

    def transfer(_session, entries):
        set_queue(_session, entries)
        worker = threading.Thread(target=replay, name="submission-replay-observer")
        workers.append(worker)
        worker.start()
        assert reached.wait(10), "observer never reached the custody boundary"
        assert attempted.is_set(), "replay returned a status without observing the history lock"
        assert replies == [], "replay exposed a partially transferred admission"

    monkeypatch.setattr(server, "_ac_set_queue", transfer)
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *_a, **_k: None)
    try:
        assert server._drain_queued_prompt("drain", sid, session) is True
    finally:
        for worker in workers:
            worker.join(10)
            assert not worker.is_alive()
        session["history_lock"] = lock
    assert replies[0]["result"]["status"] == "started"
