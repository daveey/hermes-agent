"""Identity custody across redirect fallback and queue dispatch faults (PR 5351)."""
import pytest

from agent.interrupt_control import InterruptControlMixin
from tests.tui_gateway.test_failed_turn_retention import turn_env as turn_env  # noqa: PLC0414 -- pytest fixture reexport
from tests.tui_gateway.test_prompt_submission_identity import _pending, _submit
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414 -- pytest fixture reexport
from tui_gateway import server


@pytest.mark.parametrize("consumed", [False, True])
def test_redirect_tool_fallback_retains_exact_correction_custody(live, turn_env, monkeypatch, consumed):
    sid, _, session, _, emitted = live
    assert _submit(sid, "original", "original-id")["result"]["status"] == "started"
    agent = session["agent"] = InterruptControlMixin()
    agent._executing_tools = True
    agent._interrupt_requested = False
    agent._supports_active_turn_redirect = True
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "interrupt")
    assert _submit(sid, "late correction", "late-id")["result"]["status"] == "started"
    if consumed:
        assert agent._drain_pending_steer() == "late correction"
    leftover = agent._drain_leftover_steer()
    monkeypatch.setattr(server, "_prepare_turn_input", lambda *_a: None)
    server._run_prompt_submit("finish", sid, session, "original")
    dispatched = []
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *_a, **_k: dispatched.append(_a[3]))
    server._run_post_turn_followups("finish", sid, session, {"pending_steer": leftover}, None)
    assert dispatched == ([] if consumed else ["late correction"])
    assert session.get("_turn_submission_ids", []) == ([] if consumed else ["late-id"])
    assert _submit(sid, "late correction", "late-id")["result"]["status"] == (
        "terminal" if consumed else "started")
    frames = [p["pending_submissions"] for event, _, p in emitted
              if event == "session.info" and isinstance(p, dict) and "pending_submissions" in p]
    assert consumed or all(frames), "unread correction retired before its successor"
    assert _pending(emitted) == ([] if consumed else [
        {"admission_id": "late-id", "input_id": "late-id", "status": "started", "user": ""}])


@pytest.mark.parametrize("route", ["steer", "queue"])
def test_same_text_distinct_identity_survives_queue_sanitization(live, turn_env, monkeypatch, route):
    sid, _, session, _, emitted = live
    assert _submit(sid, "same words", "original-id")["result"]["status"] == "started"
    agent = session["agent"] = InterruptControlMixin()
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: route)
    assert _submit(sid, "same words", "new-id")["result"]["status"] == (
        "started" if route == "steer" else "queued")
    leftover = agent._drain_leftover_steer()
    monkeypatch.setattr(server, "_prepare_turn_input", lambda *_a: None)
    server._run_prompt_submit("finish", sid, session, "same words")
    assert (session.get("queued_prompt") or {}).get("submission_ids") == ["new-id"]
    # An unrelated later arrival invokes the legacy queue scrub again.
    with session["history_lock"]:
        session["inflight_turn"] = {"user": "same words"}
        server._enqueue_prompt(session, "later correction", None)
        server._drop_queued_duplicates_of_inflight_user(session)
    assert session["queued_prompt"]["submission_ids"] == ["new-id"]
    assert session["queued_prompt"]["text"].startswith("same words")
    dispatched = []
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *_a, **_k: dispatched.append(_a[3]))
    server._run_post_turn_followups("finish", sid, session, {"pending_steer": leftover}, None)
    assert dispatched and dispatched[0].startswith("same words")
    assert session["_turn_submission_ids"] == ["new-id"]
    assert _submit(sid, "same words", "new-id")["result"]["status"] == "started"
    assert [r["input_id"] for r in _pending(emitted)] == ["new-id"]


@pytest.mark.parametrize("fault", ["exception", "refused", "compute_refused"])
def test_inline_queued_dispatch_fault_publishes_settled_pending(live, monkeypatch, fault):
    sid, _, session, _, emitted = live
    assert _submit(sid, "original", "original-id")["result"]["status"] == "started"
    assert _submit(sid, "queued work", "queued-id", queued=True)["result"]["status"] == "queued"
    session["running"] = False

    def fail(*_args, **_kwargs):
        if fault == "exception":
            raise RuntimeError("injected startup failure before worker/finalizer")
        return False

    monkeypatch.setattr(server, "_run_prompt_submit", fail)
    if fault == "compute_refused":
        monkeypatch.setattr(server, "_session_uses_compute_host", lambda *_: True)
        monkeypatch.setattr(server, "_submit_prompt_to_compute_host", lambda *_a, **_k: {
            "error": {"message": "injected dispatch refusal"}})
    server._run_post_turn_followups("finish", sid, session, {}, None)
    assert session["running"] is False
    assert server._submission_snapshot(session) == {"pending_submissions": []}
    assert _pending(emitted) == [], "connected client retained stale started admission"
    assert _submit(sid, "queued work", "queued-id")["result"]["status"] == "terminal"
