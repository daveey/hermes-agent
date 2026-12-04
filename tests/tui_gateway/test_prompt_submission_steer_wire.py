"""The shared Desktop wire fixture must match actual serve producer frames."""
import json
from pathlib import Path

import pytest

from agent.interrupt_control import InterruptControlMixin
from tests.tui_gateway.test_failed_turn_retention import turn_env as turn_env  # noqa: PLC0414
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tests.tui_gateway.test_prompt_submission_identity import _submit
from tui_gateway import server


@pytest.mark.parametrize("consumed", [False, True])
def test_ticketed_steer_wire_matches_desktop_transfer_contract(live, turn_env, monkeypatch, consumed):
    sid, _, session, _, emitted = live
    assert _submit(sid, "original", "original")["result"]["status"] == "started"
    agent = session["agent"] = InterruptControlMixin()
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "steer")
    assert _submit(sid, "unread correction", "correction")["result"]["status"] == "started"
    if consumed:
        assert agent._drain_pending_steer()  # real ticket consumption
    monkeypatch.setattr(server, "_prepare_turn_input", lambda *_: None)
    monkeypatch.setattr(server, "_drain_queued_prompt", lambda *_: False)
    server._run_prompt_submit("finish", sid, session, "original")
    frames = [p["pending_submissions"] for event, _, p in emitted
              if event == "session.info" and isinstance(p, dict) and "pending_submissions" in p]
    fixture = Path(__file__).resolve().parents[2] / "apps/desktop/src/store/serve-unread-steer-wire.json"
    expected = json.loads(fixture.read_text())
    if consumed:
        expected[-1] = []
    assert frames == expected
    assert server._submission_snapshot(session)["pending_submissions"] == expected[-1]
