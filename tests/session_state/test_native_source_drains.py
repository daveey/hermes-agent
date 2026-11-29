"""Source drain/retry proofs without a background cadence. [daveey]"""
import sqlite3

from hermes_session_state_events import BoardWatcher, install_watchers


def test_install_owns_leases_without_ticks(store, tmp_path, monkeypatch):
    import hermes_session_state_native as native
    closed = []

    class Watch:
        def __init__(self, *args, **kwargs):
            pass
        def close(self):
            closed.append(1)
        def check(self):
            pass

    monkeypatch.setattr(native, 'NativeSourceWatch', Watch)
    monkeypatch.setattr(native, 'board_coverage', lambda source: ((), ()))
    owners = install_watchers(store, state_path=tmp_path / 'missing.db', user_steps_path=None)
    # Avoid host board enumeration; the leases themselves are real.
    owners[0].source._boards = dict
    owners[0].source._replicas = list
    owners[0].source._remote_cards = list
    store._capture_sources()
    assert store._ticks == []
    assert len(store._source_owners) == 3
    store.stop()
    assert len(closed) == 2
    assert not store._source_owners


def test_full_page_requeues_without_another_commit(store, tmp_path, monkeypatch):
    import hermes_session_state_events as events
    monkeypatch.setattr(events, 'MAX_EVENTS_PER_POLL', 2)
    path = tmp_path / 'board.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT)')
    source = BoardWatcher(store, boards=lambda: {'test': path}, replicas=list, remote_cards=list)
    seen = []
    source._local = lambda slug, task_id, conn: seen.append(task_id)
    source.set_invalidator(lambda **kw: store.invalidate_source(source, **kw))
    store.invalidate_source(source)
    store._capture_sources()
    with sqlite3.connect(path) as conn:
        conn.executemany('INSERT INTO task_events(task_id) VALUES (?)', [('a',), ('b',), ('c',)])
    store.invalidate_source(source)
    store._capture_sources()
    assert seen == ['a', 'b']
    assert source in store._dirty_sources
    store._capture_sources()
    assert seen == ['a', 'b', 'c']
    assert source not in store._dirty_sources


def test_remote_listing_failure_retries_unchanged_files(store, clock):
    calls = []
    def remote():
        calls.append(1)
        if len(calls) == 1:
            raise OSError('not ready')
        return []
    source = BoardWatcher(store, boards=dict, replicas=list, remote_cards=remote)
    source.set_invalidator(lambda **kw: store.invalidate_source(source, **kw))
    store.invalidate_source(source)
    store._capture_sources()
    assert source in store._source_retries
    clock.now += 1
    store._capture_sources()
    assert len(calls) == 2
    assert source not in store._source_retries


def test_local_commit_does_not_reread_remote_listing(store, tmp_path, monkeypatch):
    """The cross-gateway listing follows replicas and the origin ledger, not every local commit."""
    import time

    import hermes_session_state_events as events

    real = time.time_ns
    monkeypatch.setattr(events.time, 'time_ns', lambda: real() + 10 * events._RACY_NS)  # every stamp has aged
    board, replica, ledger = tmp_path / 'board.db', tmp_path / 'replica.db', tmp_path / 'origin-ledger.db'
    for path in (board, replica):
        with sqlite3.connect(path) as conn:
            conn.execute('CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT)')
    listings = []
    source = BoardWatcher(store, boards=lambda: {'test': board}, replicas=lambda: [replica],
                          remote_cards=lambda: listings.append(1) or [])
    source._listing_sources = lambda: [ledger]
    source._local = lambda slug, task_id, conn: None
    source.set_invalidator(lambda delay=0: None)  # under a native lease
    source()
    assert len(listings) == 1
    with sqlite3.connect(board) as conn:
        conn.execute("INSERT INTO task_events(task_id) VALUES ('a')")
    source()
    assert len(listings) == 1
    ledger.write_bytes(b'link')
    source()
    assert len(listings) == 2
    with sqlite3.connect(replica) as conn:
        conn.execute("INSERT INTO task_events(task_id) VALUES ('b')")
    source()
    assert len(listings) == 3
