"""Background passes take turns (``hermes_cli.background_turn``, card t_01a22586ab3c9068). [daveey]"""

from __future__ import annotations

import asyncio
import resource
import sqlite3
import threading
import time

import pytest

from hermes_cli import background_turn as bt
from hermes_cli import loop_accounting as la


@pytest.fixture(autouse=True)
def _turns():
    la.reset()
    bt.reset()
    bt.configure(True)
    try:
        yield
    finally:
        bt.configure(False)
        bt.reset()
        la.reset()


def _spawn(*targets):
    threads = [threading.Thread(target=t, daemon=True) for t in targets]
    for t in threads:
        t.start()
    return threads


def _join(threads, timeout=20):
    for t in threads:
        t.join(timeout)
        assert not t.is_alive()


def test_off_by_default_and_kill_switch(monkeypatch):
    bt.configure(False)
    assert bt.enter() is False
    with la.pass_("off"):
        pass
    assert bt.snapshot()["acquires"] == 0
    monkeypatch.setenv(bt.KILL_SWITCH_ENV, "0")
    assert bt.configure(True) is False
    monkeypatch.delenv(bt.KILL_SWITCH_ENV)
    assert bt.configure(True) is True


def test_outermost_background_passes_never_overlap():
    running, worst, mu = [0], [0], threading.Lock()

    def loop():
        for _ in range(40):
            with la.pass_("producer"):
                with mu:
                    running[0] += 1
                    worst[0] = max(worst[0], running[0])
                sum(i * i for i in range(3000))
                with mu:
                    running[0] -= 1

    _join(_spawn(*[loop] * 6))
    snap = bt.snapshot()
    assert worst[0] == 1
    assert snap["acquires"] == 240 and snap["timeouts"] == 0 and snap["held"] is False and snap["queued"] == 0


def test_ungated_without_the_turn_overlaps():
    """The control for the test above: the same loops overlap when turn-taking is off."""
    bt.configure(False)
    inside, both = threading.Barrier(2, timeout=10), []

    def loop():
        with la.pass_("producer"):
            inside.wait()
            both.append(1)

    _join(_spawn(loop, loop))
    assert len(both) == 2


def test_waiters_are_served_in_arrival_order():
    order = []

    def waiter(i):
        def run():
            with la.pass_("waiter"):
                order.append(i)
        return run

    with bt._turn.mu:  # the holder is this thread: it keeps running, so no waiter sees a blocked holder
        bt._turn._grant(threading.get_ident(), threading.get_native_id())
    threads = []
    for i in range(4):
        threads += _spawn(waiter(i))
        deadline = time.monotonic() + 5
        while bt.snapshot()["queued"] <= i and time.monotonic() < deadline:
            sum(range(2000))
    assert bt.snapshot()["queued"] == 4
    bt._turn.release()
    _join(threads)
    assert order == [0, 1, 2, 3]
    assert bt.snapshot()["handoffs"] == 4


def test_request_scopes_and_event_loops_are_never_gated():
    held = threading.Event()
    done = threading.Event()
    seen = {}

    def background():
        with la.pass_("background"):
            held.set()
            done.wait(10)

    threads = _spawn(background)
    assert held.wait(5)
    began = time.monotonic()
    with la.scope("thread/request"), la.pass_("route"):
        seen["scope"] = time.monotonic() - began

    async def on_loop():
        t0 = time.monotonic()
        with la.pass_("loop.pass"):
            return time.monotonic() - t0

    seen["loop"] = asyncio.run(on_loop())
    waits = bt.snapshot()["waits"]
    done.set()
    _join(threads)
    assert seen["scope"] < 0.04 and seen["loop"] < 0.04, seen
    assert waits == 0


def test_blocked_holder_loses_the_turn_and_requeues_at_its_next_checkpoint():
    if bt._thread_cpu(threading.get_native_id()) is None:
        pytest.skip("per-thread CPU is not readable here: the bounded wait is the only release")
    blocked, resume = threading.Event(), threading.Event()
    waited = {}

    def holder():
        with la.pass_("holder"):
            blocked.set()
            resume.wait(10)  # a lock, a subprocess, the network
            bt.checkpoint()  # queue again

    def waiter():
        t0 = time.monotonic()
        with la.pass_("waiter"):
            waited["s"] = time.monotonic() - t0
            resume.set()
            t1 = time.monotonic()
            while time.monotonic() - t1 < 0.02:
                pass  # running: the former holder queues behind it rather than taking the turn back

    threads = _spawn(holder)
    assert blocked.wait(5)
    threads += _spawn(waiter)
    _join(threads)
    snap = bt.snapshot()
    assert snap["steals"] == 1 and snap["timeouts"] == 0
    assert waited["s"] < bt.MAX_WAIT_S / 2, waited
    assert snap["held"] is False and snap["queued"] == 0


def test_bounded_wait_fails_open(monkeypatch):
    monkeypatch.setattr(bt, "MAX_WAIT_S", 0.15)
    monkeypatch.setattr(bt, "_thread_cpu", lambda tid: None)  # no stall detection (macOS)
    held, done, waited = threading.Event(), threading.Event(), {}

    def holder():
        with la.pass_("holder"):
            held.set()
            done.wait(10)

    def waiter():
        t0 = time.monotonic()
        with la.pass_("waiter"):
            waited["s"] = time.monotonic() - t0
        done.set()

    threads = _spawn(holder)
    assert held.wait(5)
    threads += _spawn(waiter)
    _join(threads)
    snap = bt.snapshot()
    assert 0.15 <= waited["s"] < 1.0, waited
    assert snap["timeouts"] == 1 and snap["steals"] == 0
    assert snap["held"] is False and snap["queued"] == 0  # the timed-out waiter's exit released nothing it did not own


def test_long_pass_yields_at_explicit_checkpoints(monkeypatch):
    monkeypatch.setattr(bt, "QUANTUM_S", 0.01)
    first, order = threading.Event(), []

    def long():
        with la.pass_("long"):
            first.set()
            for i in range(60):
                with la.pass_("long.step"):
                    t0 = time.monotonic()
                    while time.monotonic() - t0 < 0.005:
                        pass
                bt.checkpoint()
            order.append("long")

    def short():
        with la.pass_("short"):
            order.append("short")

    threads = _spawn(long)
    assert first.wait(5)
    threads += _spawn(short)
    _join(threads)
    assert order == ["short", "long"]
    assert bt.snapshot()["yields"] >= 1


def test_explicit_turn_is_reentrant_and_released_on_error():
    with pytest.raises(ValueError):
        with bt.turn():
            with bt.turn():
                assert bt.snapshot()["held"] is True
            assert bt.snapshot()["held"] is True
            raise ValueError("pass failed")
    assert bt.snapshot()["held"] is False
    with la.pass_("after"):
        assert bt.snapshot()["held"] is True
    assert bt.snapshot()["held"] is False


def test_pass_error_releases_the_turn_and_wall_excludes_the_wait():
    with pytest.raises(RuntimeError):
        with la.pass_("failing"):
            raise RuntimeError("boom")
    assert bt.snapshot()["held"] is False
    held, go = threading.Event(), threading.Event()

    def holder():
        with la.pass_("holder"):
            held.set()
            t0 = time.monotonic()
            while not go.is_set() and time.monotonic() - t0 < 5:
                pass  # running, not blocked: the waiter must wait for the hand-off

    def waiter():
        with la.pass_("waiter.wall"):
            pass

    threads = _spawn(holder)
    assert held.wait(5)
    threads += _spawn(waiter)
    deadline = time.monotonic() + 5
    while bt.snapshot()["queued"] < 1 and time.monotonic() < deadline:
        sum(range(2000))
    queued_at = time.monotonic()
    while time.monotonic() - queued_at < 0.2:
        sum(range(2000))  # the waiter stays queued behind a running holder
    go.set()
    _join(threads)
    assert la.counters()["waiter.wall"]["wall_s"] < 0.1
    assert bt.snapshot()["wait_s"] >= 0.2


def test_start_enables_turns_for_a_long_lived_role_and_config_keeps_them_off(monkeypatch):
    bt.configure(False)
    settings = {"enabled": True}
    monkeypatch.setattr(la, "_writer", lambda stop, period: None)  # no snapshot writer in this test
    monkeypatch.setattr(la, "_setting", lambda key, default: settings.get(key, default))
    la.start("serve")
    assert bt.enabled() is True
    la.stop()
    assert bt.enabled() is False
    settings["background_turn"] = False
    la.start("serve")
    assert bt.enabled() is False
    la.stop()


def _hold(done, held):
    with la.pass_("holder"):
        held.set()
        done.wait(10)


def test_request_pass_on_a_plain_thread_is_never_gated():
    """tui stdio inline RPCs run on the stdin reader thread: no scope, no loop, still a request."""
    done, held, waited = threading.Event(), threading.Event(), {}
    threads = _spawn(lambda: _hold(done, held))
    assert held.wait(5)

    def reader():
        t0 = time.monotonic()
        with la.pass_("rpc/session.list", request=True):
            waited["s"] = time.monotonic() - t0

    request = _spawn(reader)
    request[0].join(2)  # gated, it would stay queued behind the holder until ``done``
    finished = not request[0].is_alive()
    done.set()
    _join(threads + request)
    assert finished and waited["s"] < 0.1, waited
    assert bt.snapshot()["waits"] == 0


def test_rpc_dispatch_and_fact_route_passes_are_marked_as_requests():
    import inspect

    from hermes_cli import sessions_fact_routes
    from tui_gateway import rpc_dispatch

    assert 'pass_(f"rpc/{method}", request=True)' in inspect.getsource(rpc_dispatch)
    assert 'facts", request=True)' in inspect.getsource(sessions_fact_routes)


def test_timeout_bounds_the_whole_pass_not_each_nested_boundary(monkeypatch):
    monkeypatch.setattr(bt, "MAX_WAIT_S", 0.15)
    monkeypatch.setattr(bt, "QUANTUM_S", 0.0)
    monkeypatch.setattr(bt, "_thread_cpu", lambda tid: None)
    done, held, took = threading.Event(), threading.Event(), {}
    threads = _spawn(lambda: _hold(done, held))
    assert held.wait(5)

    def waiter():
        t0 = time.monotonic()
        with la.pass_("outer"):
            for _ in range(3):
                with la.pass_("inner"):
                    pass
                bt.checkpoint()
        took["s"] = time.monotonic() - t0
        done.set()

    threads += _spawn(waiter)
    _join(threads)
    assert took["s"] < 0.15 + 0.1, took  # one timeout, not one per nested boundary
    assert bt.snapshot()["timeouts"] == 1


def test_interrupted_wait_strands_no_queue_entry_and_no_depth(monkeypatch):
    done, held = threading.Event(), threading.Event()
    threads = _spawn(lambda: _hold(done, held))
    assert held.wait(5)

    class Boom(BaseException):
        pass

    def boom(self, timeout=None):
        raise Boom

    monkeypatch.setattr(threading.Event, "wait", boom)
    with pytest.raises(Boom):
        bt.enter()
    monkeypatch.undo()
    assert bt.snapshot()["queued"] == 0
    assert getattr(bt._local, "depth", 0) == 0
    done.set()
    _join(threads)
    assert bt.snapshot()["held"] is False
    with la.pass_("after"):  # a later pass takes the turn at once
        assert bt.snapshot()["held"] is True


def test_start_without_executor_scopes_takes_no_turns(monkeypatch):
    bt.configure(False)
    settings = {"enabled": True, "scopes": False}
    monkeypatch.setattr(la, "_setting", lambda key, default: settings.get(key, default))
    monkeypatch.setattr(la, "_writer", lambda stop, period: None)
    la.start("serve")
    try:
        assert bt.enabled() is False
        settings["scopes"] = True
        la.stop()
        la.start("serve")
        assert bt.enabled() is True
    finally:
        la.stop()


def test_snapshot_carries_turn_counters():
    with la.pass_("one"):
        pass
    snap = la.snapshot()["background_turn"]
    assert snap["enabled"] is True and snap["acquires"] == 1 and snap["held"] is False


def test_turns_cut_context_switches_of_row_iterating_threads(tmp_path):
    """The measured mechanism: threads that iterate sqlite rows side by side switch on every row."""
    path = str(tmp_path / "rows.db")
    conn = sqlite3.connect(path)
    conn.execute("create table t(id integer primary key, a text)")
    conn.executemany("insert into t(a) values(?)", [("x" * 40,)] * 4000)
    conn.commit()
    conn.close()

    def measure(gated: bool) -> float:
        bt.configure(gated)

        def loop():
            own = sqlite3.connect(path)
            for _ in range(12):
                with la.pass_("rows"):
                    for row in own.execute("select id, a from t"):
                        len(row[1])
            own.close()

        before = resource.getrusage(resource.RUSAGE_SELF).ru_nvcsw
        _join(_spawn(*[loop] * 6), timeout=60)
        return resource.getrusage(resource.RUSAGE_SELF).ru_nvcsw - before

    ungated, gated = measure(False), measure(True)
    assert gated * 3 < ungated, (ungated, gated)


def test_nested_passes_never_yield_the_turn_while_a_caller_holds_a_lock(monkeypatch):
    """kanban-remote-links: a pass under a lock a request takes must not re-queue at a nested boundary."""
    monkeypatch.setattr(bt, "QUANTUM_S", 0.0)
    inside, queued = threading.Event(), threading.Event()
    seen = {}

    def refresher():
        with la.pass_("refresh"):
            inside.set()
            assert queued.wait(5)
            deadline = time.monotonic() + 0.3
            while bt.snapshot()["queued"] == 0 and time.monotonic() < deadline:
                time.sleep(0.01)  # the other producer is now waiting; a nested boundary used to hand it the turn
            with la.pass_("projection"):
                pass
            seen["yields"] = bt.snapshot()["yields"]

    def other():
        assert inside.wait(5)
        queued.set()
        with la.pass_("other"):
            pass

    _join(_spawn(refresher, other))
    assert seen["yields"] == 0


def test_interrupt_after_the_turn_was_handed_over_passes_it_on(monkeypatch):
    done, held = threading.Event(), threading.Event()
    threads = _spawn(lambda: _hold(done, held))
    assert held.wait(5)
    me = threading.get_ident()
    real_wait = threading.Event.wait

    class Boom(BaseException):
        pass

    def handed_then_boom(self, timeout=None):
        with bt._turn.mu:  # the holder released and granted us the turn just before the interrupt
            bt._turn.queue.clear()
            bt._turn._grant(me, threading.get_native_id())
        raise Boom

    monkeypatch.setattr(threading.Event, "wait", handed_then_boom)
    with pytest.raises(Boom):
        bt.enter()
    monkeypatch.setattr(threading.Event, "wait", real_wait)
    assert bt.snapshot()["held"] is False and bt.snapshot()["queued"] == 0  # not stranded on a dead waiter
    done.set()
    _join(threads)


def test_holder_thread_that_ended_without_leave_is_taken_from(monkeypatch):
    monkeypatch.setattr(bt, "MAX_WAIT_S", 5.0)
    monkeypatch.setattr(bt, "_thread_cpu", lambda tid: None)  # as on macOS: only the bounded wait would release

    def leaker():
        bt.enter()  # thread ends holding the turn

    _join(_spawn(leaker))
    assert bt.snapshot()["held"] is True
    t0 = time.monotonic()
    with la.pass_("next"):
        pass
    assert time.monotonic() - t0 < 1.0
    assert bt.snapshot()["steals"] == 1 and bt.snapshot()["timeouts"] == 0
