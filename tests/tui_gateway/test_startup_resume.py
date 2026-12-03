"""desktop.auto_continue.resume_on_startup: the backend resumes every interrupted Desktop turn at boot."""

from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace

from tui_gateway import startup_resume as sr

DEAD_PID = 2 ** 22 - 3  # far above macOS/Linux pid_max defaults: never a live process


def _write(home, entries):
    p = home / "desktop" / "interrupted_turns.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(entries))


def _entry(prompt="do the thing", age=60, attempts=0, pid=DEAD_PID, auto=True):
    return {"prompt": prompt, "started_at": time.time() - age, "attempts": attempts, "auto_continue": auto,
            "writer_pid": pid}


def _markers(home):
    p = home / "desktop" / "interrupted_turns.json"
    return set(json.loads(p.read_text())) if p.exists() else set()


CFG = {"desktop": {"auto_continue": {"enabled": True, "resume_on_startup": True, "freshness_minutes": 60,
                                     "max_attempts": 2}}}

DELETED = {"error": {"code": 4007, "message": "session not found", "data": {"reason": "session_deleted"}}}


def test_enabled_by_default_and_explicit_false_disables():
    assert sr._settings({})[0] is True
    assert sr._settings({"desktop": {"auto_continue": {"resume_on_startup": False}}})[0] is False
    assert sr._settings(CFG)[0] is True
    off = {"desktop": {"auto_continue": {"enabled": False, "resume_on_startup": True}}}
    assert sr._settings(off)[0] is False


def test_filters_stale_capped_disabled_and_live_writer_markers(tmp_path):
    _write(tmp_path, {
        "fresh": _entry(age=10),
        "stale": _entry(age=7200),
        "capped": _entry(age=10, attempts=2),
        "no-auto": _entry(age=10, auto=False),
        "live": _entry(age=10, pid=os.getpid()),
    })
    pending = sr.pending_resumes(tmp_path, CFG)
    assert [row["session_key"] for row in pending] == ["fresh"]


def test_resumes_default_and_named_profile_markers(tmp_path):
    _write(tmp_path, {"root-sess": _entry(age=30)})
    work = tmp_path / "profiles" / "work"
    _write(work, {"work-sess": _entry(age=10)})

    calls = []

    def resume(rid, params):
        calls.append(params)
        return {"result": {"auto_continue": {"attempt": 1}}}

    out = sr.resume_interrupted_sessions(resume, tmp_path, CFG)
    assert calls == [
        {"session_id": "work-sess", "omit_messages": True, "profile": "work"},
        {"session_id": "root-sess", "omit_messages": True},
    ]
    assert all(r["ok"] and r["scheduled"] for r in out)


def test_one_failure_does_not_stop_the_sweep(tmp_path):
    _write(tmp_path, {"x": _entry(age=10), "y": _entry(age=20)})
    seen = []

    def resume(rid, params):
        seen.append(params["session_id"])
        if params["session_id"] == "x":
            raise RuntimeError("boom")
        return {"error": {"code": 4007, "message": "session not found"}}

    out = sr.resume_interrupted_sessions(resume, tmp_path, CFG)
    assert seen == ["x", "y"]
    assert [r["ok"] for r in out] == [False, False]


def test_lifetime_observer_retries_an_ordinary_interrupted_marker(tmp_path, monkeypatch):
    from gateway import code_skew
    from hermes_cli import config

    stop = threading.Event()
    calls = []
    waits = []
    _write(tmp_path, {"ordinary": _entry(pid=os.getpid())})
    assert sr.pending_resumes(tmp_path, CFG) == [], "boot scan must leave the live writer alone"

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            _write(tmp_path, {"ordinary": _entry()})
        else:
            stop.set()

    def resume(rid, params):
        calls.append(params)
        sr.clear_turn_marker(tmp_path, params["session_id"])
        return {"result": {"auto_continue": {"attempt": 1}}}

    monkeypatch.setattr(sr, "time", SimpleNamespace(sleep=sleep, time=time.time))
    monkeypatch.setattr(config, "load_config", lambda: CFG)
    monkeypatch.setattr(code_skew, "detect_code_skew", lambda: None)
    sr._observe_markers(resume, tmp_path, CFG, stop)
    assert calls == [{"session_id": "ordinary", "omit_messages": True}]
    assert waits == [5.0, 30.0]
    assert _markers(tmp_path) == set()


def test_start_is_noop_when_disabled(monkeypatch):
    from hermes_cli import config
    monkeypatch.setattr(config, "load_config", lambda: {"desktop": {"auto_continue": {"resume_on_startup": False}}})
    assert sr.start_startup_resume_sweep() is None


def test_deleted_session_marker_is_retired_and_not_resumed_again(tmp_path, caplog):
    _write(tmp_path, {"gone": _entry(age=10), "kept": _entry(age=20)})
    calls = []

    def resume(rid, params):
        calls.append(params["session_id"])
        return DELETED if params["session_id"] == "gone" else {"result": {"auto_continue": {"attempt": 1}}}

    caplog.set_level("INFO")
    out = sr.resume_interrupted_sessions(resume, tmp_path, CFG)

    by_key = {r["session_key"]: r for r in out}
    assert by_key["gone"].get("deleted") is True
    assert "gone" not in _markers(tmp_path), "a deleted chat's marker is retired"
    assert "kept" in _markers(tmp_path)
    assert not [r for r in caplog.records if r.levelno >= 30]
    assert any("deleted" in r.getMessage() and "gone" in r.getMessage() for r in caplog.records)

    calls.clear()
    sr.resume_interrupted_sessions(resume, tmp_path, CFG)
    assert "gone" not in calls, "no repeated recovery of a deleted chat"


def test_deleted_session_marker_retired_in_its_named_profile_home(tmp_path):
    _write(tmp_path, {"gone": _entry(age=10)})  # same key in the launch home is NOT deleted
    work = tmp_path / "profiles" / "work"
    _write(work, {"gone": _entry(age=5)})

    def resume(rid, params):
        return DELETED if params.get("profile") == "work" else {"error": {"code": 5000, "message": "db unavailable"}}

    sr.resume_interrupted_sessions(resume, tmp_path, CFG)
    assert "gone" not in _markers(work)
    assert "gone" in _markers(tmp_path), "an unreadable store is not proof of deletion"


def test_plain_not_found_is_not_proof_of_deletion(tmp_path):
    _write(tmp_path, {"absent": _entry(age=10)})
    sr.resume_interrupted_sessions(lambda rid, p: {"error": {"code": 4007, "message": "session not found"}},
                                   tmp_path, CFG)
    assert "absent" in _markers(tmp_path)


def test_permanent_refusals_and_bot_room_do_not_trigger_observer_warning_loop(tmp_path, caplog, monkeypatch):
    from gateway import code_skew
    from hermes_cli import config

    _write(tmp_path, {
        "bot-room": _entry(age=10),
        "kanban": _entry(age=20),
        "inflight": _entry(age=30),
    })
    stop = threading.Event()
    calls = []
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) >= 2:
            stop.set()

    def resume(rid, params):
        sid = params["session_id"]
        calls.append(sid)
        if sid == "bot-room":
            return {"result": {"source": "bot_room", "running": False}}
        if sid == "kanban":
            return {"error": {"code": 4132, "message": "kanban managed"}}
        return {"result": {"auto_continue_pending": True, "running": False}}

    monkeypatch.setattr(sr, "time", SimpleNamespace(sleep=sleep, time=time.time))
    monkeypatch.setattr(config, "load_config", lambda: CFG)
    monkeypatch.setattr(code_skew, "detect_code_skew", lambda: None)
    caplog.set_level("WARNING")
    sr._observe_markers(resume, tmp_path, CFG, stop)
    assert waits == [5.0, 30.0]
    assert sorted(calls) == ["bot-room", "inflight", "kanban"]
    assert not [r for r in caplog.records if r.levelno >= 30]


def test_retired_session_returns_session_deleted_and_never_materializes(tmp_path, monkeypatch):
    from persistence import RetiredSessionError
    from tui_gateway import server

    key = "20261203_042934_abcdef"
    created = []

    class FakeSessions:
        def get(self, target):
            return None

        def get_by_title(self, target):
            return None

        def create(self, spec):
            created.append(spec.session_id)
            raise RetiredSessionError(spec.session_id)

    class FakeRuntime:
        def retired_session(self, target):
            return target == key

    fake_persistence = SimpleNamespace(sessions=FakeSessions(), runtime=FakeRuntime())
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_find_live_unpersisted", lambda *a: "")
    ctx = server._Resume.__new__(server._Resume)
    ctx.rid = 1
    ctx.params = {"session_id": key, "materialize": False}
    ctx.target = key
    ctx.db = None
    ctx.owns_db = False
    ctx.found = None
    ctx.retired = False
    ctx.profile_resume_cwd = ""
    ctx.cols = 80
    ctx.profile = None
    ctx.profile_home = tmp_path
    ctx.lazy = False
    ctx.defer_history = False
    ctx.omit_messages = True
    ctx.eager_build = False
    ctx.materialize = False
    ctx.inline_images = True
    ctx.persistence = fake_persistence

    err = server._resume_locate(ctx)
    assert created == []
    assert err == {"jsonrpc": "2.0", "id": 1, "error": {
        "code": 4007, "message": "session not found", "data": {"reason": "session_deleted"},
    }}


def test_startup_sweep_handler_binds_detached_ws_transport(tmp_path, monkeypatch):
    from hermes_cli import config
    from tui_gateway import server
    from tui_gateway.transport import current_transport

    seen = []

    def fake_resume(rid, params):
        seen.append((params, current_transport()))
        return {"result": {"auto_continue": {"attempt": 1}}}

    _write(tmp_path, {"s1": _entry(age=10)})
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(config, "load_config", lambda: {"desktop": {"auto_continue": {
        "enabled": True, "resume_on_startup": True, "resume_on_startup_delay_seconds": 0,
    }}})
    monkeypatch.setitem(server._methods, "session.resume", fake_resume)
    stop = threading.Event()
    monkeypatch.setattr(sr, "_observe_markers", lambda *a, **kw: stop.set())

    t = sr.start_startup_resume_sweep(stop=stop)
    assert t is not None
    t.join(timeout=5.0)
    assert len(seen) == 1
    assert seen[0][0]["materialize"] is False
    assert seen[0][1] is server._detached_ws_transport
    assert current_transport() is None


def test_warm_reuse_under_detached_transport_keeps_reap_and_skips_lazy(monkeypatch):
    from tui_gateway import server
    from tui_gateway.transport import bind_transport, reset_transport

    sid = "warm-detached"
    session = {
        "transport": server._detached_ws_transport,
        "running": False,
        "lazy": True,
        "history_lock": threading.Lock(),
        "history": [],
        "session_key": "stored",
        "agent": None,
        "created_at": time.time(),
        "last_active": time.time(),
    }
    cancel_calls = []
    auto_calls = []
    monkeypatch.setattr(server, "_sessions", {sid: session})
    monkeypatch.setattr(server, "_pending_ws_reaps", {sid: object()})
    monkeypatch.setattr(server, "_cancel_ws_orphan_reap", lambda s: cancel_calls.append(s))
    monkeypatch.setattr(server, "_maybe_schedule_auto_continue", lambda *a: auto_calls.append(a))
    monkeypatch.setattr(server, "_live_session_payload",
                        lambda sid, sess, **kw: (server._rebind_live_transport(sid, sess, kw["transport"]),
                                                 {"session_id": sid, "message_count": 0})[1])
    monkeypatch.setattr(server, "_child_run_active", lambda *a: False)

    ctx = SimpleNamespace(rid=1, cols=80, omit_messages=True, inline_images=True,
                          target="stored", defer_history=False, profile_home=None, lazy=False)
    token = bind_transport(server._detached_ws_transport)
    try:
        resp = server._resume_reuse_live_locked(ctx, sid, session)
    finally:
        reset_transport(token)

    assert "result" in resp
    assert cancel_calls == []
    assert auto_calls == []
    assert server._detached_ws_transport not in (session.get("viewers") or {})


def test_pending_resumes_dedupes_repeated_skip_logs(tmp_path, caplog):
    import logging

    _write(tmp_path, {"s-live": _entry(age=10, pid=os.getpid())})
    skips: dict[tuple[str, str], str] = {}

    with caplog.at_level(logging.INFO, logger="tui_gateway.startup_resume"):
        assert sr.pending_resumes(tmp_path, {}, logged_skips=skips) == []
        assert sr.pending_resumes(tmp_path, {}, logged_skips=skips) == []
    skip_lines = [r.message for r in caplog.records if "marker s-live" in r.message]
    assert len(skip_lines) == 1
    assert "still alive" in skip_lines[0]

    # When the marker disappears, its dedupe entry is pruned so a future skip logs again.
    _write(tmp_path, {})
    assert sr.pending_resumes(tmp_path, {}, logged_skips=skips) == []
    assert skips == {}

    caplog.clear()
    _write(tmp_path, {"s-live": _entry(age=10, auto=False)})
    with caplog.at_level(logging.INFO, logger="tui_gateway.startup_resume"):
        assert sr.pending_resumes(tmp_path, {}, logged_skips=skips) == []
    skip_lines = [r.message for r in caplog.records if "marker s-live" in r.message]
    assert len(skip_lines) == 1
    assert "auto_continue off" in skip_lines[0]
