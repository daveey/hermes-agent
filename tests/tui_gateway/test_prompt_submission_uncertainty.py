"""Durable acceptance is not proof of completion or pending absence."""
import threading

import pytest

from tests.tui_gateway.test_prompt_submission_identity import _submit, _user_rows
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tui_gateway import server


def _cold(session):
    for key in list(session):
        if key.startswith("_submission_"):
            session.pop(key)


@pytest.mark.parametrize("retry_id", ["crashed", "unrelated"])
@pytest.mark.parametrize("cold", [True, False])
def test_crash_reservation_withholds_pending_absence(live, monkeypatch, retry_id, cold):
    sid, _, session, _, _ = live
    original = server._prompt_submit_admit

    def crash(*args, **kwargs):
        raise RuntimeError("crash after reservation before admission receipt")

    monkeypatch.setattr(server, "_prompt_submit_admit", crash)
    with pytest.raises(RuntimeError, match="crash after reservation"):
        _submit(sid, "lost work", "crashed")
    if cold:
        _cold(session)
    monkeypatch.setattr(server, "_prompt_submit_admit", original)
    replay = _submit(sid, "retry", retry_id)
    if retry_id == "crashed":
        assert replay["error"]["code"] == 4009
    assert "pending_submissions" not in server._fallback_session_info(session)


def test_foreign_context_cannot_infer_terminal_from_its_local_absence(live):
    sid, key, owner, db, _ = live
    assert _submit(sid, "still executing", "shared-id")["result"]["status"] == "started"
    foreign = dict(owner)
    _cold(foreign)
    foreign.update(running=False, history_lock=threading.Lock(), queued_prompt=None, queued_prompts=[])
    foreign.pop("_turn_submission_ids", None)
    other_sid = sid + "-foreign"
    server._sessions[other_sid] = foreign
    try:
        for _ in range(2):
            replay = _submit(other_sid, "still executing", "shared-id")
            assert replay.get("result", {}).get("status") != "terminal", replay
            assert replay.get("error", {}).get("code") == 4009, replay
            assert "pending_submissions" not in server._fallback_session_info(foreign)
        assert owner["running"] is True
        assert len(_user_rows(db, key, "still executing")) == 1
    finally:
        server._sessions.pop(other_sid, None)
