"""A retained request ledger must not starve an unrelated legal feed row."""
from __future__ import annotations

import hashlib
import contextlib
import json
import sqlite3
import threading
import time
from uuid import UUID

import pytest

from hermes_cli import kanban_containment_canonical as canonical
from hermes_cli import kanban_containment_guard as guard
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_sync_apply_budget as budget
from tests.hermes_cli import kanban_sync_support as support
from tests.hermes_cli.test_kanban_sync_apply import _ch, _task_fields


def _ledger(conn):
    digest = hashlib.sha256()
    for row in conn.execute('SELECT * FROM containment_delivery ORDER BY request_uid'):
        digest.update(json.dumps(tuple(row)).encode())
    return digest.hexdigest()


def _seed(conn):
    sync.apply_remote_changes(conn, [_ch(i+1, 'tasks', f't_{i:016x}', _task_fields())
                                    for i in range(1000)], new_cursor=1000, observers=False)
    guard.install(conn)
    sync.set_identity(conn, 'fixture', 'worker')
    state = sync.sync_state(conn)
    assert state is not None
    # Same validated operation shape as retained sender custody, without network
    # or fabricated canonical approval. Resume requests convey no unresolved stop.
    def uid(n):
        return str(UUID(int=n, version=7))

    op = dict(op='resume_contained', task='t_0000000000000001',
              client_op_id=uid(1), event_uid=uid(2),
              actor_task='t_0000000000000002', actor_run_uid=uid(3),
              payload=dict(episode=uid(4), kind='authority', summary='Verified release'))
    canonical.stage(conn, board=state['board_id'], gateway=state['gateway_id'], op=op)
    rows = []
    for i in range(1, 50000):
        item = {**op, 'client_op_id': uid(10+i), 'event_uid': uid(100000+i)}
        rows.append((item['client_op_id'], state['board_id'], state['gateway_id'],
                     json.dumps(item, sort_keys=True, separators=(',', ':'))))
    conn.execute('BEGIN IMMEDIATE')
    try:
        conn.executemany('INSERT INTO containment_delivery(request_uid,board,gateway,op_json,confirmed) '
                         'VALUES (?,?,?,?,1)', rows)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _compete(stop, ready, errors):
    try:
        with sqlite3.connect(':memory:') as db:
            ready.set()
            while not stop.is_set():
                db.execute('WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<2000) '
                           'SELECT sum(x*x) FROM n').fetchone()
    except sqlite3.Error as exc:
        errors.append(exc)


@pytest.mark.parametrize('contended', [False, True])
def test_retained_deliveries_do_not_starve_single_legal_row(tmp_path, monkeypatch, contended):
    home = support.kanban_home(tmp_path, monkeypatch)
    generator = support.synced_conn(home)
    conn = next(generator)
    stop, ready = threading.Event(), threading.Event()
    errors, workers, timings, outcomes = [], [], [], []
    try:
        _seed(conn)
        before = _ledger(conn)
        reservations = []
        original = budget.transaction_budget

        @contextlib.contextmanager
        def measured(db):
            with original(db):
                started = time.monotonic()
                try:
                    yield
                finally:
                    reservations.append(time.monotonic() - started)

        monkeypatch.setattr(budget, 'transaction_budget', measured)
        if contended:
            workers = [threading.Thread(target=_compete, args=(stop, ready, errors)) for _ in range(4)]
            for worker in workers:
                worker.start()
            assert ready.wait(2)
        change = _ch(1001, 'tasks', 't_0000000000000000', {'status': 'todo'}, version=2)
        for _ in range(3):
            started = time.monotonic()
            try:
                result = budget.apply_page(conn, [change], new_cursor=1001, observers=False)
                outcomes.append(result.applied)
            except budget.ApplyBudgetExceeded:
                outcomes.append('budget')
                assert sync.sync_state(conn)['cursor'] == 1000
                assert conn.execute('SELECT status FROM tasks WHERE id=?', (change.uid,)).fetchone()[0] == 'ready'
            timings.append(time.monotonic()-started)
            assert not conn.in_transaction
        assert _ledger(conn) == before
        assert outcomes == [1, 1, 1], (contended, outcomes, timings)
        assert sync.sync_state(conn)['cursor'] == 1001
        assert conn.execute('SELECT status FROM tasks WHERE id=?', (change.uid,)).fetchone()[0] == 'todo'
        assert budget.MAX_TRANSACTION_S == 0.25
        print(dict(contended=contended, whole_page_seconds=timings, reservation_seconds=reservations))
    finally:
        stop.set()
        for worker in workers:
            worker.join(3)
        generator.close()
    assert all(not worker.is_alive() for worker in workers)
    assert not errors
