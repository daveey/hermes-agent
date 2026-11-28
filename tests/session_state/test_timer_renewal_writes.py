"""A timer-only renewal writes the schedule column, never the whole object body. [daveey]

Review of PR #4767 measured ~530 KB/min of state.db writes for a lineage with 300 linked done cards and a
parked card, because each 60 s parked-read renewal re-serialized the whole body to change ``next_change_at``.
"""
from hermes_cli import kanban_db as kb


def _row(db, lineage='chat'):
    with db._read_ctx() as conn:
        return conn.execute('SELECT body, next_change_at, rev FROM session_state WHERE lineage = ?',
                            (lineage,)).fetchone()


def _parked(board):
    task = kb.create_task(board, title='Delivery', assignee='worker', session_id='chat')
    assert kb.schedule_task(board, task, reason='Waiting for delivery', wake_check='false',
                            awaiting={'kind': 'ci', 'ref': 'https://example.test/runs/1'})
    return task


def test_timer_only_renewal_keeps_body_bytes(db, board, store, clock):
    _parked(board)
    clock.now += 2
    before = store.recompute('chat')
    body_before, column_before, rev_before = _row(db)
    assert column_before == before['next_change_at']

    clock.now += 30
    after = store.recompute('chat')
    assert after['next_change_at'] > before['next_change_at']
    body_after, column_after, rev_after = _row(db)
    assert body_after == body_before  # no whole-object rewrite for a schedule change
    assert column_after == after['next_change_at']
    assert rev_after == rev_before

    # Every reader sees the renewed schedule spliced in.
    assert store.get('chat')['next_change_at'] == after['next_change_at']
    assert store.get('chat') == after
    assert [o['next_change_at'] for o in store.changes_since(0)] == [after['next_change_at']]
    assert len(store.pushed) == 1


def test_renewed_schedule_survives_reopen_and_repeat(db, board, store, clock, monkeypatch):
    from hermes_session_state_store import SessionStateStore

    _parked(board)
    clock.now += 2
    store.recompute('chat')
    clock.now += 30
    renewed = store.recompute('chat')
    # A recompute with the same renewed schedule is an exact no-op (no write at all).
    body, column, _ = _row(db)
    writes = []
    real_write = db._execute_write

    def counted(fn, *args, **kwargs):
        writes.append(fn)
        return real_write(fn, *args, **kwargs)

    monkeypatch.setattr(db, '_execute_write', counted)
    assert store.recompute('chat') == renewed
    assert writes == []
    monkeypatch.setattr(db, '_execute_write', real_write)
    assert _row(db)[:2] == (body, column)

    reopened = SessionStateStore(db, clock=clock)
    try:
        assert reopened._timers['chat'] == renewed['next_change_at']
        assert reopened.get('chat')['next_change_at'] == renewed['next_change_at']
    finally:
        reopened.stop()


def test_semantic_change_rewrites_body_with_current_schedule(db, board, store, clock):
    _parked(board)
    clock.now += 2
    first = store.recompute('chat')
    clock.now += 30
    store.recompute('chat')
    kb.create_task(board, title='Another', assignee='worker', session_id='chat')
    clock.now += 1
    changed = store.recompute('chat')
    assert changed['rev'] > first['rev']
    body, column, rev = _row(db)
    import json

    persisted = json.loads(body)
    assert rev == changed['rev']
    assert persisted.get('next_change_at') == column == changed['next_change_at']
