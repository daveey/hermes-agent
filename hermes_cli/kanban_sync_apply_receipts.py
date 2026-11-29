"""Local atomic custody for isolated-prefix postcommit work.

IPC is not the sole custodian. Observer invocation and awaited-card scheduling
are at-least-once: crash-after-consumption/before-ack can repeat them. Arbitrary
plugin effects are not exactly-once. Receipt SQL is never captured into the feed.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import time
import uuid

_TABLE = 'kanban_sync_apply_receipts'
_STAGE = contextvars.ContextVar('sync_apply_receipt_stage', default=None)
_TARGET = contextvars.ContextVar('sync_apply_delivery_target', default=None)
MAX_RECOVERY = 32


def exists(conn):
    return conn.execute('SELECT 1 FROM main.sqlite_master WHERE type=? AND name=?',
                        ('table', _TABLE)).fetchone() is not None


def ensure(conn):
    if exists(conn):
        return
    from hermes_cli.kanban_db_connect import write_txn
    with write_txn(conn):
        conn.execute(f'CREATE TABLE IF NOT EXISTS main.{_TABLE} ('
                     'id INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, '
                     'board_id TEXT NOT NULL, gateway_id TEXT NOT NULL, board TEXT, '
                     'observers INTEGER NOT NULL, observers_done INTEGER NOT NULL DEFAULT 0, '
                     'result TEXT NOT NULL)')


@contextlib.contextmanager
def delivery_target(live):
    """Bind the existing parent-side scheduling consumer, never a child handle."""
    token = _TARGET.set(live)
    try:
        yield
    finally:
        _TARGET.reset(token)


@contextlib.contextmanager
def staging(*, observers, board):
    token = _STAGE.set((uuid.uuid4().hex, bool(observers), board))
    try:
        yield
    finally:
        _STAGE.reset(token)


def stage(conn, result):
    """Only the isolated child sets staging; called inside the prefix transaction."""
    context = _STAGE.get()
    if context is None:
        return
    from hermes_cli import kanban_db_sync as sync
    from hermes_cli.kanban_sync_apply_worker import _result_wire
    if not conn.in_transaction:
        raise RuntimeError('apply result custody requires the prefix writer')
    result.wake_dispatcher |= sync.consume_dispatcher_wake()
    if not (context[1] or result.hooks or result.changed_fields or result.decision_asks
            or result.status_changed or result.wake_dispatcher):
        return
    request, observers, board = context
    state = sync.sync_state(conn)
    conn.execute(f'INSERT INTO main.{_TABLE} '
                 '(request_id,board_id,gateway_id,board,observers,result) VALUES (?,?,?,?,?,?)',
                 (request, state['board_id'], state['gateway_id'], board, int(observers),
                  json.dumps(_result_wire(result), separators=(',', ':'))))


def pending(conn):
    return exists(conn) and conn.execute(f'SELECT 1 FROM main.{_TABLE} LIMIT 1').fetchone() is not None


def recover(conn):
    """Service bounded pending work; return statuses, never recovered apply counts.

    Without an explicit live target only a primary observer-bearing receipt can
    use its own connection. A standalone shadow read never guesses another board
    or acknowledges scheduling that it has not actually performed.
    """
    from hermes_cli import kanban_db_sync as sync
    from hermes_cli.kanban_sync_apply_worker import _result_read
    from hermes_cli.kanban_db_connect import write_txn
    if conn.in_transaction:
        raise RuntimeError('postcommit recovery cannot run under a writer')
    changed = {}
    if not exists(conn):
        return changed
    rows = conn.execute(f'SELECT * FROM main.{_TABLE} ORDER BY id LIMIT ?', (MAX_RECOVERY,)).fetchall()
    state = sync.sync_state(conn)
    for row in rows:
        if state is None or (row['board_id'], row['gateway_id']) != (state['board_id'], state['gateway_id']):
            raise RuntimeError('pending apply result sync identity mismatch')
        result = _result_read(json.loads(row['result']))
        changed.update(result.status_changed)
        if not row['observers_done']:
            if row['observers']:
                sync._after_commit(conn, result, row['board'])
                from hermes_cli.kanban_source_refusal_block import drain
                drain(conn)
            if result.wake_dispatcher:
                sync.wake_dispatcher()
            with write_txn(conn):
                conn.execute(f'UPDATE main.{_TABLE} SET observers_done=1 WHERE id=? AND request_id=?',
                             (row['id'], row['request_id']))
        target = _TARGET.get()
        if target is None and row['observers'] and sync.board_mode(conn) == 'primary':
            target = conn
        if result.status_changed:
            if target is None:
                continue
            from hermes_cli.kanban_awaited_card_wake import _expedite
            _expedite(target, result.status_changed, time.time(), strict=True)
        with write_txn(conn):
            conn.execute(f'DELETE FROM main.{_TABLE} WHERE id=? AND request_id=?',
                         (row['id'], row['request_id']))
    return changed


def before_rebuild(conn):
    recover(conn)
    if pending(conn):
        raise RuntimeError('replica rebuild must retain pending apply-result custody')
