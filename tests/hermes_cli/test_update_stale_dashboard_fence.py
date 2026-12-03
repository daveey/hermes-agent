"""``hermes update`` stops a stale dashboard backend through its retirement fence (client side). [daveey]

Ported from the fork's ``_await_background_reviews`` (2d9f16aa2cb, 28766d9fa30). The fork's end-to-end
suite (``test_update_stale_dashboard_review.py``) drives a backend fence that counts background reviews;
this core's ``backend_retirement`` has no such counter, so these tests pin the client protocol only:
prepare+commit before the stop, keep asking while the backend reports ``background_review:<n>``, stop as
before on any other answer, and never wait past the hard cap.
"""

from __future__ import annotations

from hermes_cli import dashboard_procs as dp


class _Backend:
    def __init__(self, answers):
        self.answers = list(answers)  # per pass: (prepare_ok, idle_detail)
        self.calls: list[str] = []

    def request(self, endpoint, body):
        if body is None:
            detail = self.answers[0][1]
            self.calls.append("idle")
            self.answers.pop(0) if len(self.answers) > 1 else None
            return {"ok": True, "idle": detail is None, "detail": detail}
        self.calls.append(body["action"])
        if body["action"] == "prepare":
            if self.answers[0][0]:
                return {"ok": True, "token": "t"}
            return {"ok": False}
        return {"ok": True}


def _wire(monkeypatch, backend, *, cap=900.0):
    monkeypatch.setattr(dp, "_retirement_endpoint", lambda pid: ("127.0.0.1", 9119, "tok"))
    monkeypatch.setattr(dp, "_retirement_request", backend.request)
    monkeypatch.setattr(dp, "_review_retire_deadline_s", lambda: cap)
    monkeypatch.setattr(dp, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(dp, "_REVIEW_RETIRE_POLL_S", 0.0)


def test_idle_backend_is_fenced_before_the_stop(monkeypatch):
    backend = _Backend([(True, None)])
    _wire(monkeypatch, backend)
    dp._await_background_reviews([101])
    assert backend.calls == ["prepare", "commit"]


def test_running_review_holds_the_stop_until_the_fence_commits(monkeypatch):
    backend = _Backend([(False, "background_review:1"), (False, "background_review:1"), (True, None)])
    _wire(monkeypatch, backend)
    dp._await_background_reviews([101])
    assert backend.calls[-2:] == ["prepare", "commit"]
    assert backend.calls.count("idle") >= 2


def test_other_busy_answers_stop_as_before(monkeypatch):
    backend = _Backend([(False, "turn_in_flight")])
    _wire(monkeypatch, backend)
    dp._await_background_reviews([101])
    assert backend.calls == ["prepare", "idle"]


def test_no_reachable_fence_is_the_plain_stop(monkeypatch):
    monkeypatch.setattr(dp, "_retirement_endpoint", lambda pid: None)
    monkeypatch.setattr(dp, "_retirement_request", lambda *a: (_ for _ in ()).throw(AssertionError("no call")))
    dp._await_background_reviews([101])


def test_the_wait_never_passes_the_hard_cap(monkeypatch):
    backend = _Backend([(False, "background_review:1")])
    _wire(monkeypatch, backend, cap=0.0)
    dp._await_background_reviews([101])  # returns at the deadline instead of looping forever
    assert "commit" not in backend.calls


def test_review_windows_fall_back_when_the_fence_does_not_publish_them(monkeypatch):
    from hermes_cli import backend_retirement

    monkeypatch.delattr(backend_retirement, "BACKGROUND_REVIEW_HARD_CAP_S", raising=False)
    assert dp._review_retire_deadline_s() == dp._BACKGROUND_REVIEW_HARD_CAP_S
    monkeypatch.setattr(backend_retirement, "BACKGROUND_REVIEW_HARD_CAP_S", 42, raising=False)
    assert dp._review_retire_deadline_s() == 42.0
