"""Native source leases and semantic reads. [daveey]"""
from pathlib import Path
from types import SimpleNamespace

from hermes_session_state_events import ProcessWatcher, UserStepsWatcher, _fingerprint


def test_fingerprint_does_not_open_retained_observer(tmp_path, monkeypatch):
    import tui_gateway.kanban_replica_observer as observer

    def forbidden(*a, **kw):
        raise AssertionError('retained reader')

    monkeypatch.setattr(observer, 'fingerprint', forbidden)
    path = tmp_path / 'state.db'
    path.write_bytes(b'first')
    before = _fingerprint(path)
    Path(str(path) + '-shm').write_bytes(b'lock changes')
    assert _fingerprint(path) == before
    Path(str(path) + '-wal').write_bytes(b'commit')
    assert _fingerprint(path) != before
    before = _fingerprint(path)
    Path(str(path) + '.facts-commit').write_bytes(b'')
    assert _fingerprint(path) != before, 'the post-commit cue is part of the stamp'


def test_fresh_stamp_is_reread_once_it_ages(tmp_path, monkeypatch):
    """A commit made visible after the stat (WAL index, same-tick cue) keeps the
    stamp equal: a fresh stamp must be read again, then go silent."""
    import hermes_session_state_events as events

    path = tmp_path / 'board.db'
    path.write_bytes(b'x')
    written = path.stat().st_mtime_ns
    now = [written + 1_000_000]
    monkeypatch.setattr(events.time, 'time_ns', lambda: now[0])
    watched, retries = events._Watched(), []
    watched.set_invalidator(lambda delay=0: retries.append(delay))
    assert watched._moved(path)
    assert watched._moved(path), 'equal but fresh: not proof of no commit'
    assert retries == [0.05, 0.05]
    now[0] = written + 10 * events._RACY_NS
    assert watched._moved(path), 'the aged recheck still reads once'
    assert not watched._moved(path)
    assert not watched._moved(path)
    assert retries == [0.05, 0.05], 'an aged stamp schedules nothing'


def test_no_native_adapter_keeps_worker_tick(store, tmp_path):
    """A host without inotify must keep capturing, not fail every retry."""
    from hermes_session_state_native import lease

    calls = []

    def source():
        calls.append(1)

    assert lease(store, source, lambda: ((tmp_path / 'db',), ()), native=False) is source
    assert store._ticks == [source]
    store.run_once()
    assert calls == [1]
    store.stop()


def test_process_hint_queues_source(monkeypatch):
    import tools.process_registry_events as events
    callbacks, queued = [], []
    monkeypatch.setattr(events, 'subscribe', lambda registry, cb: callbacks.append(cb) or (lambda: None))
    store = SimpleNamespace(invalidate_source=queued.append)
    watcher = ProcessWatcher(store, object())
    callbacks[0]()
    assert queued == [watcher]


def test_user_steps_removal_notifies_prior_sessions(tmp_path):
    emitted = []
    store = SimpleNamespace(emit_session=lambda *a: emitted.append(a))
    watcher = UserStepsWatcher(store, tmp_path / 'absent')
    watcher._digests = {'session': 'old'}
    watcher()
    assert emitted == [('session', 'user_steps')]


def test_native_binding_coalesces_and_closes(store, clock, tmp_path, monkeypatch):
    from hermes_session_state_native import SourceLease
    leases, calls = [], []

    class Watch:
        def __init__(self, paths, wake, *, directories=()):
            self.wake, self.closed = wake, False
            leases.append(self)
        def check(self):
            pass
        def close(self):
            self.closed = True

    monkeypatch.setattr('hermes_session_state_native.NativeSourceWatch', Watch)
    source = lambda: calls.append(1)
    lease = SourceLease(store, source, lambda: ((tmp_path / 'db',), ()))
    store._capture_sources()
    assert calls == [1]
    leases[0].wake()
    leases[0].wake()
    store._capture_sources()
    assert calls == [1], 'a write storm shares one trailing capture'
    clock.now += SourceLease.MIN_CAPTURE_GAP_S
    store._capture_sources()
    assert calls == [1, 1]
    store._capture_sources()
    assert calls == [1, 1], 'no hint, no capture'
    assert len(leases) == 1
    lease.close()
    assert leases[0].closed
    clock.now += 1
    leases[0].wake()
    store._capture_sources()
    assert calls == [1, 1]


def test_real_native_commit_wakes_without_tick(store, clock, tmp_path):
    import sqlite3
    import sys
    import threading

    import pytest
    from hermes_session_state_native import SourceLease

    if sys.platform != 'linux':
        pytest.skip('inotify integration')
    path = tmp_path / 'source.db'
    writer = sqlite3.connect(path)
    writer.execute('CREATE TABLE items (id INTEGER)')
    writer.commit()
    notified = threading.Event()
    queued = store.invalidate_source

    def invalidate(source, **kwargs):
        queued(source, **kwargs)
        notified.set()

    store.invalidate_source = invalidate
    calls = []
    lease = SourceLease(store, lambda: calls.append(1), lambda: ((path,), ()))
    try:
        store._capture_sources()
        notified.clear()
        assert not notified.wait(0.15), 'idle source must not poll'
        writer.execute('INSERT INTO items VALUES (1)')
        writer.commit()
        assert notified.wait(2), 'a real commit must queue the source'
        clock.now += 1  # past the shared-capture window
        store._capture_sources()
        assert len(calls) == 2
    finally:
        lease.close()
        writer.close()
