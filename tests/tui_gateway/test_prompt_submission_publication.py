"""Pending authority belongs to ordered pushes and independent resume responses."""
import threading

from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tests.tui_gateway.test_prompt_submission_identity import _submit
from tui_gateway import server


def test_settled_info_cannot_retire_newer_public_admission(live, monkeypatch):
    sid, _, session, _, emitted = live
    assert _submit(sid, "first", "a")["result"]["status"] == "started"
    session["running"] = False
    server._submission_publish(sid, session)
    captured, release = threading.Event(), threading.Event()
    info = server._session_info
    errors = []

    def paused_info(*args, **kwargs):
        result = info(*args, **kwargs)
        if threading.current_thread().name == "settled-info":
            captured.set()
            assert release.wait(5)
        return result

    def settled():
        try:
            server._emit_settled_session_info(sid, session, None)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(server, "_session_info", paused_info)
    monkeypatch.setattr(server, "_reconcile_session_cwd_from_terminal", lambda *_: None)
    worker = threading.Thread(target=settled, name="settled-info")
    worker.start()
    try:
        assert captured.wait(5)
        assert _submit(sid, "new message", "b")["result"]["status"] == "started"
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert not errors, errors
    server._submission_publish(sid, session)
    frames = [p["pending_submissions"] for event, _, p in emitted
              if event == "session.info" and isinstance(p, dict) and "pending_submissions" in p]
    assert frames[-1] == server._submission_snapshot(session)["pending_submissions"], frames
    assert "pending_submissions" not in server._session_info(None, session)
    # A reconnect must still receive an independent snapshot, even after push deduplication.
    assert server._fallback_session_info(session)["pending_submissions"] == frames[-1]
