"""A commit is read however long its writer takes to publish it. [daveey]

SQLite appends and syncs WAL frames, then publishes them in the memory-mapped
index: the append is the last file event and the last stat change. These replay
that gap with a real writer process whose sync is delayed, and with the write
lock itself.
"""
import errno
import fcntl
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

import hermes_session_state_events as events
from hermes_session_state_events import BoardWatcher
from hermes_session_state_store import SessionStateStore

linux = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='inotify and /proc/locks')

SHIM = r'''
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <unistd.h>
static void nap(void) { const char *v = getenv("PROBE_SYNC_DELAY_MS"); if (v) usleep(atoi(v) * 1000); }
int fsync(int fd) { static int (*real)(int); if (!real) real = dlsym(RTLD_NEXT, "fsync"); nap(); return real(fd); }
int fdatasync(int fd) { static int (*real)(int); if (!real) real = dlsym(RTLD_NEXT, "fdatasync"); nap(); return real(fd); }
'''

WRITER = r'''
import sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute('PRAGMA journal_mode=WAL')
conn.execute('PRAGMA synchronous=FULL')
for i in range(int(sys.argv[2])):
    time.sleep(0.4)
    conn.execute('INSERT INTO task_events(task_id) VALUES (?)', (f't{i}',))
conn.close()
'''


@pytest.fixture(scope='module')
def slow_sync(tmp_path_factory):
    """LD_PRELOAD shim delaying fsync/fdatasync in the writer process only."""
    compiler = shutil.which('cc') or shutil.which('gcc')
    if not sys.platform.startswith('linux') or compiler is None:
        pytest.skip('needs Linux and a C compiler')
    root = tmp_path_factory.mktemp('shim')
    (root / 'shim.c').write_text(SHIM)
    subprocess.run([compiler, '-shared', '-fPIC', '-o', str(root / 'shim.so'), str(root / 'shim.c'), '-ldl'],
                   capture_output=True, text=True, check=True)
    return root / 'shim.so'


@pytest.mark.parametrize('mode', ['lease', 'tick'])
def test_commit_published_after_a_slow_sync_is_read(db, tmp_path, monkeypatch, slow_sync, mode):
    """No cue, no later write: the last commit of a writer whose sync outlasts
    every stat recheck must still reach the source."""
    from hermes_session_state_native import lease

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    board = tmp_path / 'board.db'
    with sqlite3.connect(board) as conn:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT)')
    keeper = sqlite3.connect(board)  # a live gateway keeps the board open, so -shm outlives the writer
    keeper.execute('SELECT 1').fetchall()
    store = SessionStateStore(db, home=tmp_path, reconcile_s=0)
    seen = []
    source = BoardWatcher(store, boards=lambda: {'test': board}, replicas=list, remote_cards=list)
    source._local = lambda slug, tid, conn: seen.append(tid)
    owner = lease(store, source, lambda: ((board,), ()), native=mode == 'lease')
    if owner is not source:
        store._source_owners.append(owner)
    try:
        store.run_once()  # baseline cursor
        store.start(tick_s=0.1)
        writer = tmp_path / 'writer.py'
        writer.write_text(WRITER)
        env = dict(os.environ, LD_PRELOAD=str(slow_sync), PROBE_SYNC_DELAY_MS='400')
        subprocess.run([sys.executable, str(writer), str(board), '3'], env=env, check=True, timeout=60)
        deadline = time.monotonic() + 5
        while 't2' not in seen and time.monotonic() < deadline:
            time.sleep(0.02)
        assert seen == ['t0', 't1', 't2'], 'a commit published after its sync was never read'
    finally:
        store.stop()
        keeper.close()


class _Lock:
    """Hold SQLite's WAL write lock (byte 120 of -shm) the way a writer inside a commit does."""

    def __init__(self, path):
        self.fd = os.open(str(path) + '-shm', os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.lockf(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 120)

    def release(self):
        os.close(self.fd)


@linux
def test_stamp_is_not_trusted_while_a_writer_holds_the_write_lock(tmp_path, monkeypatch):
    path = tmp_path / 'board.db'
    path.write_bytes(b'db')
    Path(str(path) + '-wal').write_bytes(b'frames appended, not yet published')
    aged = time.time_ns() + 3600 * 10**9  # every stamp is older than the racy window
    monkeypatch.setattr(events.time, 'time_ns', lambda: aged)
    watched, retries = events._Watched(), []
    watched.set_invalidator(lambda delay=0: retries.append(delay))
    writer = _Lock(path)
    try:
        assert watched._moved(path)
        assert watched._moved(path), 'the commit is still in flight: the stamp proves nothing'
        assert watched._moved(path)
        assert retries == [events._IN_FLIGHT_S] * 3
    finally:
        writer.release()
    assert watched._moved(path), 'the read after the writer left'
    assert not watched._moved(path)
    assert not watched._moved(path)
    assert retries == [events._IN_FLIGHT_S] * 3, 'no writer, no recheck'


@linux
def test_probe_sees_this_process_and_other_processes(tmp_path):
    from hermes_cli.sqlite_commit_probe import available, commit_in_flight

    assert available()
    path = tmp_path / 'x.db'
    assert not commit_in_flight(path), 'no -shm: no WAL connection'
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('CREATE TABLE t (a)')
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute('BEGIN')
    reader.execute('SELECT * FROM t').fetchall()
    assert not commit_in_flight(path), 'a reader holds no write lock'
    conn.execute('BEGIN IMMEDIATE')
    assert commit_in_flight(path)
    conn.execute('COMMIT')
    assert not commit_in_flight(path)
    other = subprocess.Popen(
        [sys.executable, '-c', 'import sqlite3,sys\nc=sqlite3.connect(sys.argv[1],isolation_level=None)\n'
         'c.execute("BEGIN IMMEDIATE")\nprint("held",flush=True)\nsys.stdin.readline()\nc.execute("COMMIT")\n'
         'print("done",flush=True)\nsys.stdin.readline()', str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline().strip() == 'held'
        assert commit_in_flight(path)
        other.stdin.write('\n')
        other.stdin.flush()
        assert other.stdout.readline().strip() == 'done'
        assert not commit_in_flight(path)
    finally:
        other.kill()
        other.wait()
        reader.close()
        conn.close()


def test_polled_source_keys_on_data_version_not_stats(tmp_path, monkeypatch):
    """No native adapter: the tick path keeps the exact key it had."""
    def forbidden(path):
        raise AssertionError('a stat is not a change key')

    monkeypatch.setattr(events, '_fingerprint', forbidden)
    path = tmp_path / 'board.db'
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute('PRAGMA journal_mode=WAL')
    writer.execute('CREATE TABLE t (a)')
    watched = events._Watched()
    try:
        assert watched._moved(path)
        assert not watched._moved(path)
        writer.execute('INSERT INTO t VALUES (1)')
        assert watched._moved(path)
        assert not watched._moved(path)
    finally:
        from tui_gateway.kanban_replica_observer import reset

        reset()
        writer.close()


def test_unreadable_lock_table_keeps_the_polled_key(store, tmp_path, monkeypatch):
    from hermes_cli import sqlite_commit_probe
    from hermes_session_state_native import lease

    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.setattr(sqlite_commit_probe, 'available', lambda: False)
    source = lambda: None
    assert lease(store, source, lambda: ((tmp_path / 'db',), ())) is source
    assert store._ticks == [source]


class _Watch:
    last = None

    def __init__(self, paths, wake, *, members=()):
        self.wake = wake
        _Watch.last = self

    def check(self):
        pass

    def close(self):
        pass


def test_wall_clock_step_does_not_defer_a_hint(store, clock, tmp_path, monkeypatch):
    import hermes_session_state_native as native

    elapsed = [500.0]
    store._elapsed = lambda: elapsed[0]
    monkeypatch.setattr(native, 'NativeSourceWatch', _Watch)
    calls = []
    lease = native.SourceLease(store, lambda: calls.append(1), lambda: ((tmp_path / 'db',), ()))
    store._capture_sources()
    clock.now -= 3600  # NTP step or VM resume
    _Watch.last.wake()
    assert store._wait_s() < native.SourceLease.MIN_CAPTURE_GAP_S + 0.001
    elapsed[0] += native.SourceLease.MIN_CAPTURE_GAP_S
    store._capture_sources()
    assert calls == [1, 1]
    lease.close()


def test_source_is_read_while_no_watch_can_be_armed(store, clock, tmp_path, monkeypatch, caplog):
    import hermes_session_state_native as native

    state = {'limit': True}

    def watch(paths, wake, *, members=()):
        if state['limit']:
            raise OSError(errno.ENOSPC, 'inotify watch limit reached')
        return _Watch(paths, wake, members=members)

    monkeypatch.setattr(native, 'NativeSourceWatch', watch)
    reads = []
    lease = native.SourceLease(store, lambda: reads.append(1), lambda: ((tmp_path / 'db',), ()))
    with caplog.at_level('WARNING'):
        for _ in range(5):
            store._capture_sources()
            store._capture_sources()  # not due again before the deadline
            clock.now += native.SourceLease.UNCOVERED_RETRY_S
    assert len(reads) == 5
    assert len([r for r in caplog.records if 'no native coverage' in r.getMessage()]) == 1
    state['limit'] = False
    store._capture_sources()
    assert len(reads) == 6 and lease not in store._source_retries, 'covered again: hints only'
    lease.close()


@linux
def test_member_directory_hints_on_membership_not_on_writes(tmp_path):
    from hermes_cli.annotation_file_events import FileEvents

    logs = tmp_path / 'logs'
    logs.mkdir()
    log = logs / 'worker.log'
    log.write_text('start\n')
    with FileEvents() as watch:
        watch.replace((tmp_path / 'board.db',), members=(logs,))
        with open(log, 'a') as handle:
            handle.write('line\n')
        assert not watch.wait(0.2), 'an append to an unnamed child is no board hint'
        (logs / 'new-board.db').write_bytes(b'')
        assert watch.wait(2), 'a new child is a discovery hint'
        (tmp_path / 'board.db-wal').write_bytes(b'frames')
        assert watch.wait(2), 'named files still hint on every write'
