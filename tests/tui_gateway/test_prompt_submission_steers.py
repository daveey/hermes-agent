"""Unconsumed corrections retain exact submission custody across turn settlement."""

import threading

import pytest

from agent.interrupt_control import InterruptControlMixin
from tests.tui_gateway.test_failed_turn_retention import turn_env as turn_env  # noqa: PLC0414 -- pytest fixture reexport
from tests.tui_gateway.test_prompt_submission_identity import _pending, _submit
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414 -- pytest fixture reexport
from tui_gateway import server

_THREAD = threading.Thread


@pytest.mark.parametrize("consumed", [0, 1, 2])
def test_only_unconsumed_steers_follow_the_successor(live, turn_env, monkeypatch, consumed):
    sid, _key, session, _db, emitted = live
    assert _submit(sid, "original", "original-id")["result"]["status"] == "started"
    agent = session["agent"] = InterruptControlMixin()
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "steer")
    corrections = [("first correction", "first-id"), ("second correction", "second-id")]
    for index, (text, identity) in enumerate(corrections):
        assert _submit(sid, text, identity)["result"]["status"] == "started"
        if index < consumed:
            assert agent._drain_pending_steer() == text
    # Exercise the real finalizer drain: ticketed leftovers stay buffered for settlement.
    leftover = agent._drain_leftover_steer()
    monkeypatch.setattr(server, "_prepare_turn_input", lambda *_a: None)
    server._run_prompt_submit("finish", sid, session, "original")
    dispatched = []
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *_a, **_k: dispatched.append(_a[3]))
    server._run_post_turn_followups("finish", sid, session, {"pending_steer": leftover}, None)
    assert session.get("_turn_submission_ids", []) == [identity for _, identity in corrections[consumed:]]
    assert [[line for line in text.splitlines() if line] for text in dispatched] == (
        [[text for text, _ in corrections[consumed:]]] if consumed < 2 else [])
    assert [(row["input_id"], row["status"]) for row in _pending(emitted)] == [
        (identity, "started") for _, identity in corrections[consumed:]]
    for index, (text, identity) in enumerate(corrections):
        assert _submit(sid, text, identity)["result"]["status"] == ("terminal" if index < consumed else "started")
    # No authoritative empty snapshot may precede the successor when work remains.
    if consumed < 2:
        snapshots = [payload["pending_submissions"] for event, _, payload in emitted
                     if event == "session.info" and isinstance(payload, dict) and "pending_submissions" in payload]
        assert snapshots and all(snapshots)


def test_real_turn_settlement_requeues_before_idle_info(live, turn_env, monkeypatch):
    sid, _key, session, _db, _emitted = live
    assert _submit(sid, "original", "original-id")["result"]["status"] == "started"
    session["agent"] = InterruptControlMixin()
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "steer")
    assert _submit(sid, "late correction", "late-id")["result"]["status"] == "started"
    monkeypatch.setattr(server, "_prepare_turn_input", lambda *_a: None)
    monkeypatch.setattr(server, "_drain_queued_prompt", lambda *_a: False)
    observed = []
    monkeypatch.setattr(server, "_emit_settled_session_info", lambda *_a: observed.append(
        server._fallback_session_info(session).get("pending_submissions")))
    server._run_prompt_submit("finish", sid, session, "original")
    assert observed == [[{"admission_id": "late-id", "input_id": "late-id",
                          "status": "queued", "user": "late correction"}]]


@pytest.mark.parametrize("consume", [False, True])
def test_completion_waits_for_correction_acceptance_before_idle(live, turn_env, monkeypatch, consume):
    sid, _key, session, _db, _emitted = live
    assert _submit(sid, "original", "original-id")["result"]["status"] == "started"
    accepted, release, reached, finished = (threading.Event() for _ in range(4))
    mutex = threading.RLock()

    class ObservedLock:
        def __enter__(self):
            if threading.current_thread().name == "settle-correction":
                reached.set()
            mutex.acquire()
            return self

        def __exit__(self, *_args):
            mutex.release()

    session["_submission_correction_lock"] = ObservedLock()

    class PausedAgent(InterruptControlMixin):
        def steer(self, text, **kwargs):
            result = super().steer(text, **kwargs)
            if consume:
                assert self._drain_pending_steer() == text
            accepted.set()
            assert release.wait(10)
            return result

    session["agent"] = PausedAgent()
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "steer")
    monkeypatch.setattr(server, "_prepare_turn_input", lambda *_a: None)
    monkeypatch.setattr(server, "_drain_queued_prompt", lambda *_a: False)
    monkeypatch.setattr(server, "_emit_settled_session_info", lambda *_a: None)
    replies = []

    def finish():
        try:
            server._run_prompt_submit("finish", sid, session, "original")
        finally:
            finished.set()
            reached.set()

    sender = _THREAD(target=lambda: replies.append(_submit(sid, "racing correction", "racing-id")))
    completer = _THREAD(target=finish, name="settle-correction")
    sender.start()
    try:
        assert accepted.wait(10)
        completer.start()
        assert reached.wait(10)
        assert not finished.is_set(), "turn settled while correction acceptance was unresolved"
    finally:
        release.set()
        sender.join(10)
        if completer.ident is not None:
            completer.join(10)
    assert not sender.is_alive() and not completer.is_alive()
    assert replies[0]["result"]["status"] in ("started", "queued")
    assert _submit(sid, "racing correction", "racing-id")["result"]["status"] == (
        "terminal" if consume else "queued")


def test_consumed_correction_does_not_follow_unrelated_queued_work(live, turn_env, monkeypatch):
    sid, _key, session, _db, _emitted = live
    assert _submit(sid, "original", "original-id")["result"]["status"] == "started"
    agent = session["agent"] = InterruptControlMixin()
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "steer")
    assert _submit(sid, "consumed", "consumed-id")["result"]["status"] == "started"
    assert agent._drain_pending_steer() == "consumed"
    assert _submit(sid, "unrelated", "queued-id", queued=True)["result"]["status"] == "queued"
    monkeypatch.setattr(server, "_prepare_turn_input", lambda *_a: None)
    server._run_prompt_submit("finish", sid, session, "original")
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *_a, **_k: None)
    assert server._drain_queued_prompt("drain", sid, session)
    assert session["_turn_submission_ids"] == ["queued-id"]
    assert _submit(sid, "consumed", "consumed-id")["result"]["status"] == "terminal"


def test_unticketed_legacy_agent_queues_canonical_steer_without_calling_it(live, monkeypatch):
    sid, _key, session, _db, _emitted = live
    assert _submit(sid, "original", "original-id")["result"]["status"] == "started"

    class OldAgent:
        def steer(self, _text):
            pytest.fail("canonical correction cannot be settled by this legacy agent")

    session["agent"] = OldAgent()
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "steer")
    assert _submit(sid, "correction", "correction-id")["result"]["status"] == "queued"
    assert session["queued_prompt"]["submission_ids"] == ["correction-id"]
