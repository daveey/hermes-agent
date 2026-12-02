"""Tests for async session outcome refresh triggers on process spawn and exit."""

from __future__ import annotations

import threading

import pytest

import hermes_state
import hermes_state_outcome as hso
from hermes_cli import aurora_sessions
from tools.process_registry import ProcessRegistry, ProcessSession
from tools.process_registry_outcome import _refresh_one, notify_process_outcome, wait_for_pending


@pytest.fixture
def registry():
    return ProcessRegistry()


def test_spawn_and_exit_trigger_session_outcome_refresh(registry, monkeypatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(hso, "refresh_outcome", lambda sid, trigger: calls.append((sid, trigger)) or {})

    # Process without an owning session never triggers an outcome refresh.
    unowned = ProcessSession(id="proc_unowned", command="sleep 1", cwd="/", task_id="default")
    unowned_done = threading.Event()
    registry._track_started(unowned, lambda s: unowned_done.wait(timeout=2.0), "test-unowned")
    unowned_done.set()
    registry._move_to_finished(unowned)
    wait_for_pending(timeout=2.0)
    assert calls == []

    # Process owned via parent_session_id triggers refresh on spawn, exit, and reused-PID close.
    owned = ProcessSession(id="proc_owned", command="sleep 60", cwd="/", task_id="task", parent_session_id="sess_1")
    started = threading.Event()
    release = threading.Event()

    def hold(s):
        started.set()
        release.wait(timeout=2.0)

    registry._track_started(owned, hold, "test-owned")
    assert started.wait(timeout=2.0)
    assert wait_for_pending("sess_1", timeout=2.0)
    assert ("sess_1", "notice") in calls

    before_exit = len(calls)
    release.set()
    owned.mark_exited(0, "exited", "test")
    assert registry._move_to_finished(owned) is True
    assert wait_for_pending("sess_1", timeout=2.0)
    assert len(calls) > before_exit

    reused = ProcessSession(
        id="proc_reused", command="sleep 60", cwd="/", task_id="task", session_key="session:sess_2"
    )
    registry._running[reused.id] = reused
    registry._close_reused_detached(reused)
    assert wait_for_pending("sess_2", timeout=2.0)
    assert ("sess_2", "notice") in calls

    # Pruned uncollected detached process triggers refresh on exit too.
    gone = ProcessSession(
        id="proc_gone", command="sleep 60", cwd="/", task_id="task", parent_session_id="sess_3", detached=True
    )
    registry._running[gone.id] = gone
    registry._prune_uncollected_detached(gone)
    assert wait_for_pending("sess_3", timeout=2.0)
    assert ("sess_3", "notice") in calls


def test_coalesces_concurrent_triggers_in_order(monkeypatch):
    entered = threading.Event()
    proceed = threading.Event()
    calls: list[str] = []

    def slow_refresh(sid, trigger):
        calls.append(f"{sid}:{trigger}:{len(calls)}")
        if len(calls) == 1:
            entered.set()
            proceed.wait(timeout=2.0)
        return {}

    monkeypatch.setattr(hso, "refresh_outcome", slow_refresh)
    sess = ProcessSession(id="proc_c", command="sleep 1", cwd="/", task_id="task", parent_session_id="sess_coal")
    notify_process_outcome(sess, "notice")
    assert entered.wait(timeout=2.0)
    # Queue multiple overlapping triggers while the first request is in flight: coalesced into 1 follow-up.
    notify_process_outcome(sess, "notice")
    notify_process_outcome(sess, "notice")
    proceed.set()
    assert wait_for_pending("sess_coal", timeout=2.0)
    assert len(calls) == 2


def test_refresh_one_gates_missing_store_vs_aurora(tmp_path, monkeypatch):
    import sqlite3
    import agent.safe_worker_policy as swp

    called = []
    missing_db = tmp_path / "missing.db"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(hermes_state, "_default_db_path", lambda: missing_db)
    monkeypatch.setattr(aurora_sessions, "is_aurora_primary_enabled", lambda: False)
    monkeypatch.setattr(swp, "_current_policy", lambda: None)
    orig_refresh = hso.refresh_outcome

    # Unmodified real function without Aurora or SQLite db file is skipped without creating a DB file.
    _refresh_one("sess_skip", "notice")
    assert not missing_db.exists()

    # Inside a managed worker under SQLite mode, an existing state.db must still never be opened.
    real_db = tmp_path / "state.db"
    real_db.write_bytes(b"")
    monkeypatch.setattr(hermes_state, "_default_db_path", lambda: real_db)
    monkeypatch.setattr(swp, "_current_policy", lambda: object())
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("managed worker opened SQLite"))
    _refresh_one("sess_worker_sqlite", "notice")

    # Enabling Aurora primary runs real refresh_outcome even from a managed worker (zero SQLite).
    monkeypatch.setattr(aurora_sessions, "is_aurora_primary_enabled", lambda: True)
    monkeypatch.setattr(aurora_sessions, "refresh_session_outcome", lambda sid, **kw: called.append((sid, kw)) or None)
    monkeypatch.setattr(aurora_sessions, "get_session", lambda sid, **kw: {"id": sid, "parent_session_id": None})
    assert callable(orig_refresh)
    _refresh_one("sess_aurora", "notice")
    assert called and called[-1][0] == "sess_aurora"
