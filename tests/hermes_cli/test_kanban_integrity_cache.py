"""Fresh quick probes and bounded full-check scheduling, using real SQLite."""
import json
import os
import sqlite3
import time

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_integrity_cache as cache
from tests.hermes_cli.test_kanban_db_lock_safety import _board


def test_second_cold_connect_runs_quick_check_not_full(tmp_path, monkeypatch):
    db = _board(tmp_path)
    statements = []
    real = kbc._sqlite_connect
    def traced(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn
    monkeypatch.setattr(kbc, '_sqlite_connect', traced)
    with kbc.connect_closing(db):
        pass
    assert 'PRAGMA integrity_check' in statements
    statements.clear()
    kbc._INITIALIZED_PATHS.discard(str(db.resolve()))
    with kbc.connect_closing(db):
        pass
    assert 'PRAGMA quick_check(1)' in statements
    assert 'PRAGMA integrity_check' not in statements


def test_cached_verdict_cannot_hide_same_inode_corruption(tmp_path):
    db = _board(tmp_path)
    with kbc.connect_closing(db):
        pass
    identity = kbc._db_file_identity(db)
    assert cache.recent(db.resolve(), identity)
    # Corrupt an existing b-tree page without replacing inode/header identity.
    with sqlite3.connect(db) as conn:
        page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='tasks'").fetchone()[0]
        size = conn.execute('PRAGMA page_size').fetchone()[0]
    # No live SQLite handle remains; this test's byte write cannot drop locks.
    with db.open('r+b') as stream:
        stream.seek((page - 1) * size)
        stream.write(b'\xff')
    assert kbc._db_file_identity(db) == identity
    kbc._INITIALIZED_PATHS.discard(str(db.resolve()))
    with pytest.raises(kbc.KanbanDbCorruptError) as caught:
        kbc.connect(db)
    assert caught.value.backup_path.exists()


@pytest.mark.parametrize('age', [-10, 600, 601, 999999])
def test_expired_or_future_full_verdict_is_not_reused(tmp_path, age):
    db = tmp_path / 'board.db'
    cache.remember(db, (1, 2), time.time() - age)
    assert not cache.recent(db, (1, 2))


def test_verdict_binds_identity_and_does_not_refresh_when_read(tmp_path):
    db = tmp_path / 'board.db'
    cache.remember(db, (1, 2), time.time())
    assert cache.recent(db, (1, 2))
    assert not cache.recent(db, (1, 3))
    marker = cache._marker(db)
    before = marker.read_bytes()
    assert cache.recent(db, (1, 2))
    assert marker.read_bytes() == before
    marker.chmod(0o666)
    assert not cache.recent(db, (1, 2))
    marker.unlink()
    assert not cache.recent(db, (1, 2))
    marker.symlink_to(tmp_path / 'missing')
    assert not cache.recent(db, (1, 2))


def test_malformed_marker_is_miss(tmp_path):
    db = tmp_path / 'board.db'
    marker = cache._marker(db)
    for data in ('{', '[]', 'null', '{}', json.dumps({'version': 1, 'identity': [1, 2], 'started_at': 'bad'})):
        marker.write_text(data)
        assert not cache.recent(db, (1, 2))


def test_replacement_during_probe_does_not_publish(tmp_path, monkeypatch):
    db = _board(tmp_path)
    other = tmp_path / 'replacement.db'
    other.write_bytes(db.read_bytes())
    def replaced(path):
        os.replace(other, db)
        return ['ok'], None
    monkeypatch.setattr(kbc, '_probe_for_corruption', replaced)
    assert kbc._healthy_preprobe_identity(db) is None
    assert not cache._marker(db).exists()


def test_stranded_sidecars_do_not_consume_shared_verdict(tmp_path, monkeypatch):
    db = _board(tmp_path)
    monkeypatch.setattr(kbc, '_stranded_sidecars', lambda path: ['deleted-wal'])
    monkeypatch.setattr(cache, 'recent', lambda *a: pytest.fail('stranded process trusted marker'))
    assert kbc._healthy_preprobe_identity(db) is None
