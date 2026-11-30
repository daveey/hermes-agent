"""Notification queue controls: no cadence without legacy ticks. [daveey]"""
import threading


def test_idle_wait_has_only_semantic_deadlines(store):
    store._reconcile_s = 0
    store._timers.clear()
    assert store._wait_s() is None
    store._timers['session'] = store._clock() + 12
    assert store._wait_s() == 12
    store.invalidate_source(lambda: None, delay=3)
    assert store._wait_s() == 3


def test_native_hint_coalesces_but_during_read_is_retained(store):
    calls = []

    def source():
        calls.append(1)
        if len(calls) == 1:
            store.invalidate_source(source)

    store.invalidate_source(source)
    store.invalidate_source(source)
    store._capture_sources()
    assert len(calls) == 1
    store._capture_sources()
    assert len(calls) == 2
    store._capture_sources()
    assert len(calls) == 2


def test_failed_capture_retries_only_at_deadline(store, clock):
    calls = []

    def source():
        calls.append(1)
        if len(calls) == 1:
            raise OSError('unavailable')

    store.invalidate_source(source)
    store._capture_sources()
    store._capture_sources()
    assert len(calls) == 1
    clock.now += 1
    store._capture_sources()
    assert len(calls) == 2
    assert not store._source_retries


def test_queued_hint_starts_worker_without_periodic_tick(store):
    store._reconcile_s = 0
    store._timers.clear()
    captured = threading.Event()
    store.invalidate_source(captured.set)
    store.start()
    try:
        assert captured.wait(2)
    finally:
        store.stop()
    store.invalidate_source(captured.set)
    assert not store._dirty_sources


def test_worker_pass_is_accounted_and_takes_the_background_turn(store):
    """Each wake of the worker is one accounted pass, so it runs in turn with the other background passes."""
    from hermes_cli import background_turn, loop_accounting

    store._reconcile_s = 0
    store._timers.clear()
    loop_accounting.reset()
    background_turn.reset()
    background_turn.configure(True)
    held = []
    captured = threading.Event()

    def source():
        held.append(background_turn.snapshot()["held"])
        captured.set()

    store.invalidate_source(source)
    store.start()
    try:
        assert captured.wait(2)
    finally:
        store.stop()
        background_turn.configure(False)
        background_turn.reset()
    assert held == [True]
    assert loop_accounting.counters()["session_state.pass"]["runs"] >= 1
    assert background_turn.snapshot()["held"] is False
    loop_accounting.reset()


def test_immediate_hint_supersedes_retry(store):
    source = lambda: None
    store.invalidate_source(source, delay=10)
    store.invalidate_source(source, delay=20)
    assert store._source_retries[source] == store._clock() + 10
    store.invalidate_source(source)
    assert source not in store._source_retries
    assert source in store._dirty_sources


def test_legacy_ticks_keep_compatibility(store):
    store._reconcile_s = 0
    store._timers.clear()
    store.add_tick(lambda: None)
    assert abs(store._wait_s() - store._tick_s) < 0.001
