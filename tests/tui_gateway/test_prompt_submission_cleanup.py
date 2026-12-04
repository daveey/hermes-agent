"""Invocation cleanup must not release a successor's durable custody."""
import threading
from types import SimpleNamespace

from tui_gateway import owner_forward, server
from tests.tui_gateway.test_prompt_submission_identity import _submit, _user_rows
from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414


def test_refused_forward_wrapper_cannot_release_successor_reservation(live, monkeypatch):
    sid, key, session, db, _ = live
    released, finish_first, successor_gate, finish_successor = (threading.Event() for _ in range(4))
    results, errors = {}, []
    release = server._submission_release
    calls = []

    def slot(*args):
        calls.append(threading.current_thread().name)
        if threading.current_thread().name == "first":
            return SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY")
        if threading.current_thread().name == "successor":
            successor_gate.set()
            assert finish_successor.wait(10)
        return None

    def forward(*args, **kwargs):
        raise owner_forward.OwnerRefused("precommit refusal")

    def paused_release(*args, **kwargs):
        release(*args, **kwargs)
        if kwargs.get("refused_forward"):
            released.set()
            assert finish_first.wait(10)

    monkeypatch.setattr(server, "_ensure_active_session_slot", slot)
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)
    monkeypatch.setattr(owner_forward, "forward_prompt", forward)
    monkeypatch.setattr(server, "_submission_release", paused_release)

    def submit(name):
        try:
            results[name] = _submit(sid, "cleanup work", "cleanup-id", rid=name)
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=submit, args=("first",), name="first")
    successor = threading.Thread(target=submit, args=("successor",), name="successor")
    first.start()
    try:
        assert released.wait(10)
        successor.start()
        assert successor_gate.wait(10)
        token = server._submission_record(session, "cleanup-id")["nonce"]
        finish_first.set()
        first.join(10)
        assert not first.is_alive()
        retained = server._submission_record(session, "cleanup-id")
        assert retained["state"] == "reserved", retained
        assert retained["nonce"] == token
        assert _submit(sid, "cleanup work", "cleanup-id", rid="third")["error"]["code"] == 4009
    finally:
        finish_first.set()
        finish_successor.set()
        first.join(10)
        if successor.ident is not None:
            successor.join(10)
    assert not errors, errors
    assert results["successor"]["result"]["status"] == "started"
    assert len(_user_rows(db, key, "cleanup work")) == 1


def test_durable_replay_route_survives_memory_eviction_after_unlock(live, monkeypatch):
    sid, key, session, db, _ = live
    identity = "route-id"
    assert server._submission_replay("reserve", sid, session, identity, {"text": "route work"}) is None
    assert server._submission_forward(session, identity)
    calls = []

    def forward(*args, **kwargs):
        calls.append(kwargs["submission_id"])
        return {"status": "queued", "admission_id": "owner-route"}

    class EvictOnUnlock:
        def __init__(self):
            self.lock = threading.Lock()

        def __enter__(self):
            self.lock.acquire()

        def __exit__(self, *args):
            self.lock.release()
            # A retained ledger is a cache, not authority to change a journaled route.
            session.get("_submission_ledger", {}).pop(identity, None)

    monkeypatch.setattr(server, "_RESERVE_LOCK", EvictOnUnlock())
    monkeypatch.setattr(owner_forward, "forward_prompt", forward)
    response = _submit(sid, "route work", identity)
    assert calls == [identity], response
    assert response["result"]["forwarded"] is True
    assert response["result"]["status"] == "queued"
    assert server._submission_record(session, identity)["state"] == "forwarded"
    assert not _user_rows(db, key, "route work")


def test_stale_owner_refusal_between_replay_fence_and_route_keeps_owner(live, monkeypatch):
    sid, key, session, db, _ = live
    first_dial, replay_fenced, refuse, route = (threading.Event() for _ in range(4))
    results, errors, calls = {}, [], []
    monkeypatch.setattr(server, "_ensure_active_session_slot",
                        lambda *_: SimpleNamespace(ledger_status="started", reason="SESSION_OWNER_BUSY"))
    monkeypatch.setattr(owner_forward, "forwardable", lambda *_: True)

    class PauseReplayUnlock:
        def __init__(self):
            self.lock = threading.Lock()

        def __enter__(self):
            self.lock.acquire()

        def __exit__(self, *args):
            self.lock.release()
            if threading.current_thread().name == "replay":
                replay_fenced.set()
                assert route.wait(10)

    def forward(*args, **kwargs):
        calls.append(kwargs["submission_id"])
        if len(calls) == 1:
            first_dial.set()
            assert refuse.wait(10)
            raise owner_forward.OwnerRefused("precommit refusal")
        return {"status": "started", "admission_id": "owner-overlap"}

    def submit(name):
        try:
            results[name] = _submit(sid, "owner work", "owner-id", rid=name)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(server, "_RESERVE_LOCK", PauseReplayUnlock())
    monkeypatch.setattr(owner_forward, "forward_prompt", forward)
    first = threading.Thread(target=submit, args=("first",), name="first")
    replay = threading.Thread(target=submit, args=("replay",), name="replay")
    first.start()
    try:
        assert first_dial.wait(10)
        replay.start()
        assert replay_fenced.wait(10)
        refuse.set()
        first.join(10)
        assert not first.is_alive()
    finally:
        refuse.set()
        route.set()
        first.join(10)
        if replay.ident is not None:
            replay.join(10)
    assert not errors, errors
    assert not first.is_alive() and not replay.is_alive()
    assert "error" in results["first"]
    assert calls == ["owner-id", "owner-id"], results
    assert results["replay"]["result"]["status"] == "started"
    assert server._submission_record(session, "owner-id")["state"] == "forwarded"
    assert not _user_rows(db, key, "owner work")
