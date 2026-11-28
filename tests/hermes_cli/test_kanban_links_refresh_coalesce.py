"""Deadline-driven refresh admission, with no wall-clock sleeps."""
from contextvars import ContextVar
import threading

from hermes_cli.kanban_links_refresh import ScopeRefresher
from tests.waiting import wait_until


class ClockCondition(threading.Condition):
    """Expose timed waits; tests advance the clock instead of waiting three seconds."""

    def __init__(self):
        super().__init__()
        self.now = 100.0
        self.waits = []
        self.waiting = threading.Event()

    def wait(self, timeout=None):
        self.waits.append(timeout)
        self.waiting.set()
        return super().wait()  # advance() delivers the deadline wake deterministically

    def advance(self, seconds):
        with self:
            self.now += seconds
            self.waiting.clear()
            self.notify_all()
        assert self.waiting.wait(5)


def owner_for(refresh, capacity=4):
    condition = ClockCondition()
    owner = ScopeRefresher(refresh, capacity, clock=lambda: condition.now)
    owner._ready = condition
    return owner, condition


def settle(owner, condition):
    wait_until(lambda: not owner.busy, timeout=5)
    assert condition.waiting.wait(5)


def test_completed_polls_coalesce_until_floor_with_first_context_and_no_poll_to_wake():
    origin = ContextVar('coalescing_origin', default='outside')
    calls = []
    owner, condition = owner_for(lambda scope: calls.append((scope, condition.now, origin.get())))
    scope = ('A',)
    owner.submit(scope)
    settle(owner, condition)
    origin.set('trailing')
    owner.submit(scope)
    with owner._ready:
        for _ in range(50):
            origin.set('later')
            owner.submit(scope)
    condition.advance(2.999)
    assert len(calls) == 1
    assert owner.busy
    assert 0 < condition.waits[-1] < 0.002
    condition.advance(0.001)
    settle(owner, condition)
    assert calls == [(scope, 100.0, 'outside'), (scope, 103.0, 'trailing')]
    assert condition.waits[-1] is None


def test_unrelated_scope_is_not_blocked_behind_cooling_scope():
    calls = []
    owner, condition = owner_for(calls.append)
    owner.submit(('A',))
    settle(owner, condition)
    owner.submit(('A',))
    owner.submit(('B',))
    wait_until(lambda: len(calls) == 2, timeout=5)
    assert calls == [('A',), ('B',)]
    owner.drain(('A',), timeout=0)
    settle(owner, condition)


def test_cooldown_state_is_bounded_without_eviction_bypassing_floor():
    calls = []
    owner, condition = owner_for(calls.append, capacity=2)
    for scope in [('A',), ('B',)]:
        owner.submit(scope)
        settle(owner, condition)
    owner.submit(('C',))
    owner.submit(('A',))
    owner.submit(('overflow',))
    condition.advance(2)
    assert calls == [('A',), ('B',)]
    assert len(owner._next_start) == len(owner._pending) == 2
    condition.advance(1)
    settle(owner, condition)
    assert calls == [('A',), ('B',), ('C',), ('A',)]
    assert len(owner._next_start) <= 2
    condition.advance(3)
    assert owner._next_start == {}


def test_drain_cancels_trailing_context_and_resume_preserves_cooldown():
    calls = []
    owner, condition = owner_for(calls.append)
    scope = ('A',)
    owner.submit(scope)
    settle(owner, condition)
    owner.submit(scope)
    owner.drain(scope, timeout=0)
    owner.submit(scope)
    assert not owner.busy
    owner.resume(scope)
    owner.submit(scope)
    condition.advance(2)
    assert calls == [scope]
    condition.advance(1)
    settle(owner, condition)
    assert calls == [scope, scope]


def test_failure_retries_only_at_floor_and_worker_survives():
    calls = []

    def refresh(scope):
        calls.append(scope)
        if len(calls) == 1:
            raise RuntimeError('controlled refresh failure')

    owner, condition = owner_for(refresh)
    owner.submit(('A',))
    settle(owner, condition)
    worker = owner._worker
    owner.submit(('A',))
    condition.advance(2)
    assert calls == [('A',)]
    condition.advance(1)
    settle(owner, condition)
    assert calls == [('A',), ('A',)]
    assert owner._worker is worker


def test_floor_is_from_start_not_completion_and_active_polls_still_coalesce():
    """A check that outlasts the floor still starts its trailing check on the floor measured from its START: here
    0.5 s of work earns the cost floor of 5 s from the start, not 5 s after completion."""
    entered, release = threading.Event(), threading.Event()
    calls = []

    def refresh(scope):
        calls.append((scope, condition.now))
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)

    owner, condition = owner_for(refresh)
    owner.submit(('A',))
    assert entered.wait(5)
    try:
        for _ in range(20):
            owner.submit(('A',))
        with condition:
            condition.now += 0.5
    finally:
        release.set()
    settle(owner, condition)
    assert calls == [(('A',), 100.0)]
    owner.submit(('A',))
    condition.advance(4.25)  # 104.75: past the plain floor, short of the cost floor
    assert calls == [(('A',), 100.0)]
    condition.advance(0.25)
    settle(owner, condition)
    assert calls == [(('A',), 100.0), (('A',), 105.0)]


def _slow_owner(seconds):
    """A refresher whose first check of each scope takes ``seconds`` on the test clock."""
    calls, slow = [], set()

    def refresh(scope):
        calls.append((scope, condition.now))
        if scope not in slow:
            slow.add(scope)
            with condition:
                condition.now += seconds

    owner, condition = owner_for(refresh)
    return owner, condition, calls


def test_slow_check_delays_its_next_start_in_proportion_to_its_cost():
    """Hub 2026-11-28: an 8.8 s projection restarted on the 3 s floor was always in flight. Its next start is now
    COST_FACTOR times its duration after its start."""
    from hermes_cli import kanban_links_refresh as refresh_module

    owner, condition, calls = _slow_owner(1.0)
    scope = ('A',)
    owner.submit(scope)
    settle(owner, condition)
    assert condition.now == 101.0
    owner.submit(scope)
    for _ in range(20):
        owner.submit(scope)  # display polls during the cooldown coalesce into the one trailing check
    due = 100.0 + refresh_module.COST_FACTOR * 1.0
    assert due == 110.0
    condition.advance(8.75)  # 109.75
    assert calls == [(scope, 100.0)], 'restarted on the three-second floor'
    assert owner.busy
    condition.advance(0.25)
    settle(owner, condition)
    assert calls == [(scope, 100.0), (scope, due)]
    # The second check was instant: the plain floor applies again.
    owner.submit(scope)
    condition.advance(2.75)
    assert len(calls) == 2
    condition.advance(0.25)
    settle(owner, condition)
    assert calls[-1] == (scope, due + 3.0)


def test_cost_floor_is_capped_and_per_scope():
    from hermes_cli import kanban_links_refresh as refresh_module

    owner, condition, calls = _slow_owner(10.0)
    owner.submit(('A',))
    settle(owner, condition)
    owner.submit(('A',))
    owner.submit(('B',))  # another scope is not behind A's cooldown
    wait_until(lambda: len(calls) == 2 and condition.now == 120.0, timeout=5)
    condition.advance(0)  # A's trailing check is still queued: wait for the worker to park on its deadline
    assert calls == [(('A',), 100.0), (('B',), 110.0)]
    assert refresh_module.COST_FACTOR * 10.0 > refresh_module.MAX_FLOOR_S
    assert condition.now == 120.0 and refresh_module.MAX_FLOOR_S == 30.0
    condition.advance(9.75)
    assert len(calls) == 2
    condition.advance(0.25)
    settle(owner, condition)
    assert calls[-1] == (('A',), 100.0 + refresh_module.MAX_FLOOR_S)
    assert len(owner._next_start) <= 4


def test_failed_slow_check_also_earns_its_cost_floor():
    calls = []

    def refresh(scope):
        calls.append(condition.now)
        if len(calls) == 1:
            with condition:
                condition.now += 0.5
            raise RuntimeError('controlled refresh failure')

    owner, condition = owner_for(refresh)
    owner.submit(('A',))
    settle(owner, condition)
    owner.submit(('A',))
    condition.advance(4.25)
    assert calls == [100.0]
    condition.advance(0.25)
    settle(owner, condition)
    assert calls == [100.0, 105.0]


def test_next_start_bounds():
    from hermes_cli.kanban_links_refresh import next_start

    assert next_start(10.0, 10.0) == 13.0
    assert next_start(10.0, 10.25) == 13.0
    assert next_start(10.0, 11.0) == 20.0
    assert next_start(10.0, 500.0) == 40.0
    assert next_start(10.0, 9.0) == 13.0  # a clock that went backwards never shortens the floor
