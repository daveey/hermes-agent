"""Isolated completion retires sidecar admission identities through the real callback."""
from types import SimpleNamespace

import pytest

from tests.tui_gateway.test_prompt_submission_identity import _pending, _submit
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tui_gateway import server


@pytest.mark.parametrize("terminal", ["turn.done", "turn.error"])
def test_isolated_completion_retires_pending_even_when_child_emitted_info(live, monkeypatch, terminal):
    sid, key, session, _, emitted = live
    callbacks = []

    def submit_turn(frame, *, on_complete):
        assert frame["session_key"] == key
        callbacks.append(on_complete)

    monkeypatch.setattr(server, "_load_dashboard_process_isolation_config", lambda: {"turn_isolation": True})
    monkeypatch.setattr(server, "_get_compute_host_supervisor", lambda *_: SimpleNamespace(submit_turn=submit_turn))
    response = _submit(sid, "isolated", "isolated-id")
    assert response["result"].get("turn_isolation") is True, response
    assert _pending(emitted)[0]["input_id"] == "isolated-id"
    # A different owner-held admission must survive this local turn's completion.
    server._submission_owner_pending(sid, session, "owner-id", "owner-admission", "queued")
    assert len(callbacks) == 1
    callbacks[0]({"type": terminal, "sid": sid, "session_key": key, "session_info_emitted": True})
    assert session["running"] is False
    assert _pending(emitted) == [{"admission_id": "owner-admission", "input_id": "owner-id",
                                  "status": "queued", "user": ""}]
