"""Integrity cache regressions exercise an actually armed snapshot fast path."""
import os
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_integrity_cache as cache
from tests.hermes_cli.test_kanban_db_lock_safety import _board


def changed_board(tmp_path):
    db = _board(tmp_path)
    identity = kbc._healthy_preprobe_identity(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute('CREATE TABLE changed_generation(value)')
        conn.commit()
    return db, identity


def test_transient_quick_open_retries(tmp_path, monkeypatch):
    db, identity = changed_board(tmp_path)
    real = kbc._sqlite_connect
    attempts = []
    def flaky(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise sqlite3.OperationalError('disk I/O error')
        return real(*args, **kwargs)
    monkeypatch.setattr(kbc, '_sqlite_connect', flaky)
    monkeypatch.setattr(kbc.time, 'sleep', lambda seconds: None)
    assert kbc._healthy_preprobe_identity(db) == identity
    assert len(attempts) == 2


def test_exhausted_transient_quick_probe_is_not_corruption(tmp_path, monkeypatch):
    db, _identity = changed_board(tmp_path)
    attempts = []
    def failed(*args, **kwargs):
        attempts.append(1)
        raise sqlite3.OperationalError('disk I/O error')
    monkeypatch.setattr(kbc, '_sqlite_connect', failed)
    monkeypatch.setattr(kbc.time, 'sleep', lambda seconds: None)
    with pytest.raises(sqlite3.OperationalError, match='disk I/O error'):
        kbc._healthy_preprobe_identity(db)
    assert len(attempts) == kbc._PROBE_TRANSIENT_RETRIES


@pytest.mark.parametrize('failure,transient', [
    (sqlite3.OperationalError('disk I/O error'), True),
    (sqlite3.DatabaseError('database disk image is malformed'), False),
])
def test_quick_execute_failure_closes_handle_and_retries_only_transient(tmp_path, monkeypatch, failure, transient):
    db, identity = changed_board(tmp_path)
    real = kbc._sqlite_connect
    closed = []
    attempts = []
    class FailedProbe:
        def execute(self, statement):
            raise failure
        def close(self):
            closed.append(1)
    def flaky(*args, **kwargs):
        attempts.append(1)
        return FailedProbe() if len(attempts) == 1 else real(*args, **kwargs)
    monkeypatch.setattr(kbc, '_sqlite_connect', flaky)
    monkeypatch.setattr(kbc.time, 'sleep', lambda seconds: None)
    assert kbc._healthy_preprobe_identity(db) == (identity if transient else None)
    assert closed == [1]
    assert len(attempts) == (2 if transient else 1)


def test_same_inode_corruption_invalidates_armed_snapshot_with_mtime_restored(tmp_path, monkeypatch):
    db = _board(tmp_path)
    identity = kbc._healthy_preprobe_identity(db)
    marker = cache.load(db.resolve(), identity)
    assert marker['snapshot'] == cache.snapshot(db.resolve())
    scans = []
    real = kbc._sqlite_connect
    monkeypatch.setattr(kbc, '_sqlite_connect', lambda *a, **kw: scans.append(1) or real(*a, **kw))
    assert kbc._healthy_preprobe_identity(db) == identity
    assert not scans
    with closing(sqlite3.connect(db)) as conn:
        page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='tasks'").fetchone()[0]
        size = conn.execute('PRAGMA page_size').fetchone()[0]
    assert marker['snapshot'] == cache.snapshot(db.resolve())
    st = db.stat()
    with db.open('r+b') as stream:
        stream.seek((page - 1) * size)
        stream.write(b'\xff')
    os.utime(db, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert kbc._healthy_preprobe_identity(db) is None
    assert scans


def test_rollback_journal_participates_in_snapshot(tmp_path):
    db = tmp_path / 'test.db'
    db.write_bytes(b'database')
    before = cache.snapshot(db)
    journal = tmp_path / 'test.db-journal'
    journal.write_bytes(b'journal')
    assert cache.snapshot(db) != before
    journal.unlink()
    assert cache.snapshot(db) == before


def test_quick_probe_rechecks_database_identity(tmp_path, monkeypatch):
    db, identity = changed_board(tmp_path)
    real = kbc._sqlite_connect
    identities = iter([identity, (identity[0], identity[1] + 1)])
    monkeypatch.setattr(kbc, '_db_file_identity', lambda path: next(identities))
    monkeypatch.setattr(kbc, '_sqlite_connect', real)
    assert kbc._healthy_preprobe_identity(db) is None


def test_marker_symlink_to_valid_marker_is_rejected(tmp_path):
    db = tmp_path / 'test.db'
    cache.remember(db, (1, 2), time.time())
    marker = cache._marker(db)
    target = tmp_path / 'valid-marker'
    marker.rename(target)
    marker.symlink_to(target)
    assert cache.load(db, (1, 2)) is None


def test_foreign_uid_marker_is_rejected(tmp_path, monkeypatch):
    db = tmp_path / 'test.db'
    cache.remember(db, (1, 2), time.time())
    real = os.fstat
    def foreign(fd):
        st = real(fd)
        fields = {name: getattr(st, name) for name in dir(st) if name.startswith('st_')}
        fields['st_uid'] = os.getuid() + 1
        return SimpleNamespace(**fields)
    monkeypatch.setattr(cache.os, 'fstat', foreign)
    assert cache.load(db, (1, 2)) is None
