"""Previous snapshot dependency certificates: work bounds and exact page parity."""
import pytest

import hermes_state_rank_memo as memo
from tests.hermes_state import test_rank_memo as support

# Retain the real SessionDB fixture and its cache cleanup.
db = support.db


def seed(db):
    support._seed(db, 40)
    support._write(db, "UPDATE sessions SET end_reason = 'compression' WHERE id = 's0039'")
    support._write(db, "INSERT INTO sessions (id, source, started_at, last_activity_at, message_count, parent_session_id, end_reason) VALUES ('middle', 'cli', ?, ?, 1, 's0039', 'compression')", (support._BASE + 100, support._BASE + 100))
    support._write(db, "INSERT INTO sessions (id, source, started_at, last_activity_at, message_count, parent_session_id) VALUES ('leaf', 'cli', ?, ?, 1, 'middle')", (support._BASE + 200, support._BASE + 200))
    support._page(db, project_compression_tips=False)


def spy(monkeypatch):
    touched = []
    original = memo._rerank

    def rerank(entry, relatives, restricted):
        def record(ids):
            touched.extend(ids)
            return restricted(ids)
        return original(entry, relatives, record)
    monkeypatch.setattr(memo, '_rerank', rerank)
    return touched


def test_unrelated_write_does_not_rank_old_roots(db, monkeypatch):
    seed(db)
    touched = spy(monkeypatch)
    for i in range(3):
        support._write(db, "UPDATE sessions SET title = ? WHERE id = 's0000'", (str(i),))
        rows = support._page(db, project_compression_tips=False)
        assert rows == support._exact(db, monkeypatch, project_compression_tips=False)
    assert touched == ['s0000'] * 3


@pytest.mark.parametrize('sql', [
    "DELETE FROM sessions WHERE id = 'leaf'",
    "DELETE FROM sessions WHERE id = 'middle'",
    "UPDATE sessions SET parent_session_id = 's0001' WHERE id = 'leaf'",
    "UPDATE sessions SET parent_session_id = NULL WHERE id = 'middle'",
    "UPDATE sessions SET end_reason = NULL WHERE id = 'middle'",
    "UPDATE sessions SET archived = 1 WHERE id = 'leaf'",
    "UPDATE sessions SET message_count = 0 WHERE id = 'middle'",
])
def test_old_ancestry_and_admission_match_oracle(db, monkeypatch, sql):
    seed(db)
    # Legacy/raw writers may leave dangling children; the normal writer enforces FK.
    import sqlite3
    with sqlite3.connect(db.db_path) as conn:
        conn.execute(sql)
    for tips in (False, True):
        assert support._page(db, project_compression_tips=tips) == support._exact(db, monkeypatch, project_compression_tips=tips)


def test_ineligible_descendant_is_in_certificate(db, monkeypatch):
    seed(db)
    support._write(db, "UPDATE sessions SET archived = 1 WHERE id = 'middle'")
    support._page(db, project_compression_tips=False)
    import hermes_state_recency as recency
    entry = next(iter(next(iter(recency._STORES.values())).rank_memo.entries.values()))
    assert 's0039' in entry.dependencies['leaf']
    support._write(db, "UPDATE sessions SET archived = 0 WHERE id = 'middle'")
    assert support._page(db, project_compression_tips=False) == support._exact(db, monkeypatch, project_compression_tips=False)


def test_overflow_keeps_conservative_root_ranking(db, monkeypatch):
    monkeypatch.setattr(memo, '_MAX_DEPENDENCIES', 1)
    seed(db)
    touched = spy(monkeypatch)
    support._write(db, "UPDATE sessions SET title = 'new' WHERE id = 's0000'")
    assert support._page(db, project_compression_tips=False) == support._exact(db, monkeypatch, project_compression_tips=False)
    assert 's0039' in touched


def test_incremental_overflow_discards_certificate(db, monkeypatch):
    import hermes_state_recency as recency
    monkeypatch.setattr(memo, '_MAX_DEPENDENCIES', 2)
    seed(db)
    rank = next(iter(recency._STORES.values())).rank_memo
    assert next(iter(rank.entries.values())).dependencies is not None
    support._write(db, "INSERT INTO sessions (id, source, started_at, message_count, parent_session_id) VALUES ('extra', 'cli', ?, 1, 'middle')", (support._BASE,))
    assert support._page(db, project_compression_tips=False) == support._exact(db, monkeypatch, project_compression_tips=False)
    entry = next(iter(rank.entries.values()))
    assert entry.dependencies is None and entry.descendants == {}
    support._write(db, "DELETE FROM sessions WHERE id = 'leaf'")
    assert support._page(db, project_compression_tips=False) == support._exact(db, monkeypatch, project_compression_tips=False)


def test_cycle_safe_capture_and_incremental_retirement(db):
    import threading
    seed(db)
    support._write(db, "UPDATE sessions SET parent_session_id = 'leaf' WHERE id = 's0039'")
    rank = memo.RankMemo(threading.Lock())
    rows = [('s0039', 1, 1, 1)]
    with db._read_ctx() as conn:
        entry = rank.put(conn, ('cycle',), rows)
        assert entry.descendants == {'s0039': {'s0039', 'middle', 'leaf'}}
        # Retention does not scan an unchanged root again.
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            kept = rank.put(conn, ('cycle',), rows, entry, {'unrelated'})
        finally:
            conn.set_trace_callback(None)
        assert kept.dependencies is entry.dependencies
        assert not any('WITH RECURSIVE deps' in sql for sql in statements)
        evicted = rank.put(conn, ('cycle',), [('s0038', 1, 1, 1)], kept, {'s0038'})
        assert evicted.dependencies == {} and evicted.descendants == {}


def test_failed_dependency_refresh_cannot_reuse_partial_map(db):
    import sqlite3
    import threading
    seed(db)
    rank = memo.RankMemo(threading.Lock())
    rows = [('s0039', 1, 1, 1)]
    with db._read_ctx() as conn:
        entry = rank.put(conn, ('failure',), rows)

        class FailingConnection:
            def execute(self, sql, params=()):
                if sql == memo._DEPENDENCIES_SQL:
                    raise sqlite3.OperationalError('injected dependency read failure')
                return conn.execute(sql, params)

        with pytest.raises(sqlite3.OperationalError, match='injected'):
            rank.put(FailingConnection(), ('failure',), rows, entry, {'s0039'})
        assert ('failure',) not in rank.entries
        rebuilt = rank.put(conn, ('failure',), rows)
        assert rebuilt.dependencies['leaf'] == {'s0039'}


def test_new_dependency_then_detachment_is_not_lost(db, monkeypatch):
    seed(db)
    support._write(db, "UPDATE sessions SET parent_session_id = 's0038' WHERE id = 'middle'")
    assert support._page(db, project_compression_tips=False) == support._exact(db, monkeypatch, project_compression_tips=False)
    support._write(db, "UPDATE sessions SET end_reason = 'compression' WHERE id = 's0038'")
    support._page(db, project_compression_tips=False)
    support._write(db, "UPDATE sessions SET parent_session_id = NULL WHERE id = 'leaf'")
    assert support._page(db, project_compression_tips=False) == support._exact(db, monkeypatch, project_compression_tips=False)


def test_dependency_snapshot_survives_interleaved_writer(db, monkeypatch):
    seed(db)
    before = support._page(db, project_compression_tips=False)
    original = memo.project

    def interleave(conn, rank, *args):
        monkeypatch.setattr(memo, 'project', original)
        from hermes_state import SessionDB
        with SessionDB(db_path=db.db_path) as newer:
            support._write(newer, "UPDATE sessions SET parent_session_id = NULL WHERE id = 'leaf'")
            assert support._page(newer, project_compression_tips=False) == support._exact(newer, monkeypatch, project_compression_tips=False)
        return original(conn, rank, *args)
    monkeypatch.setattr(memo, 'project', interleave)
    assert support._page(db, project_compression_tips=False) == before
    assert support._page(db, project_compression_tips=False) == support._exact(db, monkeypatch, project_compression_tips=False)


def test_rollback_and_cursor_gap_do_not_certify_missing_edges(db, monkeypatch):
    import sqlite3
    import hermes_state_session_change as sc
    seed(db)
    before = support._page(db, project_compression_tips=False)
    conn = sqlite3.connect(db.db_path)
    try:
        conn.execute("UPDATE sessions SET parent_session_id = NULL WHERE id = 'leaf'")
        assert support._page(db, project_compression_tips=False) == before
        conn.rollback()
    finally:
        conn.close()
    assert support._page(db, project_compression_tips=False) == before
    db._execute_write(sc.drop_triggers)
    support._write(db, "UPDATE sessions SET parent_session_id = NULL WHERE id = 'leaf'")
    db._execute_write(sc.ensure_installed)
    rows, outcome = support._outcome(lambda: support._page(db, project_compression_tips=False))
    assert 'fallback/untrusted' in outcome
    assert rows == support._exact(db, monkeypatch, project_compression_tips=False)


@pytest.mark.parametrize('bound, certified', [(3, False), (4, True)])
def test_retained_root_pairs_count_against_the_bound(db, monkeypatch, bound, certified):
    """An untouched retained root's pairs spend the page bound: a joining root is read with what is left."""
    import threading
    support._seed(db, 2)
    for parent, kids in (('s0000', 'ab'), ('s0001', 'cd')):
        for kid in kids:
            support._write(db, "INSERT INTO sessions (id, source, started_at, message_count, parent_session_id) VALUES (?, 'cli', ?, 1, ?)", (kid, support._BASE, parent))
    monkeypatch.setattr(memo, '_MAX_DEPENDENCIES', bound)
    rank = memo.RankMemo(threading.Lock())
    with db._read_ctx() as conn:
        first = rank.put(conn, ('bound',), [('s0000', 1, 1, 1)])
        assert first.descendants == {'s0000': {'a', 'b'}}
        entry = rank.put(conn, ('bound',), [('s0000', 1, 1, 1), ('s0001', 1, 1, 1)], first, {'s0001'})
    if certified:
        assert entry.descendants == {'s0000': {'a', 'b'}, 's0001': {'c', 'd'}}
        assert entry.dependencies == {'a': {'s0000'}, 'b': {'s0000'}, 'c': {'s0001'}, 'd': {'s0001'}}
    else:
        assert entry.dependencies is None and entry.descendants == {}
