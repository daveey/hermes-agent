"""Actual root reservation must conserve required-v2 work before bootstrap. [daveey]"""
from dataclasses import replace
import json

import pytest

from gateway.session_worker_reservation import reserve_admission_worker
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
import hermes_state_runtime as rt
from tests.gateway import test_worker_usage_auth as auth
from tests.gateway.test_worker_admission_reservation import hello

running = auth.running
live_claim = auth.live_claim


@pytest.fixture
def reservation(live_claim):
    connection, ref, _, board = live_claim
    owner = connection.authority
    owner.db._execute_write(lambda conn: conn.execute("UPDATE worker_executions SET status='terminal'"))
    admission = rt.admit_session_input(owner.db, epoch=owner.epoch, principal_id=connection.actor.subject,
                                       session_id=ref.session_id, request_id='required-prebegin', payload={})
    rt.claim_session_input(owner.db, epoch=owner.epoch, session_id=ref.session_id)
    live = owner.sessions[ref.session_id]
    adapter = owner.runner._adapter_for_source(live.source)
    old = adapter.policies[live.source.chat_id]
    binding = dict(board[1], usage_protocol=2)
    adapter.policies[live.source.chat_id] = replace(old, kanban_json=json.dumps(binding))
    # The fixture's authenticated worker is still a real direct child of this process.
    # Find the fixture's Popen via its registered finalizer is unnecessary: retain
    # an independent child with ordinary cleanup before any owner write can fail.
    import subprocess
    import sys
    process = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)
    try:
        yield owner, dict(admission_id=admission['admission_id'], process=process,
                          principal_id=connection.actor.subject, hello=hello(process)), board, adapter, old
    finally:
        process.communicate(timeout=10)


def _reservations(board):
    with connect_closing(board[0]) as conn:
        return [json.loads(r[0]) for r in conn.execute("SELECT payload FROM task_events WHERE kind='usage_worker_reserved'")]


@pytest.mark.parametrize('lane', ['ready', 'review'])
def test_required_root_is_in_board_inventory_before_bootstrap(reservation, monkeypatch, lane):
    owner, kwargs, board, _, _ = reservation
    scope = reserve_admission_worker(owner, **kwargs)
    rows = _reservations(board)
    assert len(rows) == 1
    assert rows[0]['required_protocol'] == 2
    assert rows[0]['execution'] == {k: scope[k] for k in ('execution_id', 'generation', 'session_id', 'pid', 'birth')}
    # A released run with no begin and no worker_result must hold even in observe.
    from hermes_cli.kanban_usage_accounting import enforced
    with connect_closing(board[0]) as conn:
        kb.complete_task(conn, board[1]['task_id'], summary='fixture lifecycle only')
        assert enforced(conn, board[1]['task_id'], {'kanban': {'usage_accounting': {'mode': 'observe'}}}) == [board[1]['run_id']]
        monkeypatch.setattr('hermes_cli.config.load_config', lambda: {'kanban': {'usage_accounting': {'mode': 'observe'}}})
        conn.execute('UPDATE tasks SET status=?,current_run_id=NULL WHERE id=?', (lane, board[1]['task_id']))
        claim = kb.claim_task if lane == 'ready' else kb.claim_review_task
        assert claim(conn, board[1]['task_id']) is None
        from hermes_cli.kanban_db_sync import pop_claim_deferral
        assert pop_claim_deferral(board[1]['task_id']) == 'usage_accounting_pending'
        neighbor = kb.create_task(conn, title='independent healthy neighbor', assignee='default')
        assert kb.claim_task(conn, neighbor) is not None


def test_failed_board_reservation_cannot_commit_runtime_assignment(reservation):
    owner, kwargs, board, _, _ = reservation
    with connect_closing(board[0]) as conn:
        conn.execute("CREATE TRIGGER fixture_reservation_fail BEFORE INSERT ON task_events WHEN NEW.kind='usage_worker_reserved' BEGIN SELECT RAISE(ABORT,'fixture board failure'); END")
    import sqlite3
    with pytest.raises(sqlite3.DatabaseError, match='fixture board failure'):
        reserve_admission_worker(owner, **kwargs)
    assert owner.db._read_one("SELECT COUNT(*) FROM worker_executions WHERE execution_id LIKE 'admission-worker:%'")[0] == 0


def test_runtime_commit_failure_keeps_conservative_required_reservation(reservation):
    owner, kwargs, board, _, _ = reservation
    # AFTER INSERT abort occurs after the board-before-runtime-commit callback
    # only if the reservation is ordered ahead of the actual runtime INSERT.
    owner.db._execute_write(lambda conn: conn.execute("CREATE TRIGGER fixture_runtime_fail BEFORE INSERT ON worker_executions BEGIN SELECT RAISE(ABORT,'fixture runtime failure'); END"))
    import sqlite3
    with pytest.raises(sqlite3.DatabaseError, match='fixture runtime failure'):
        reserve_admission_worker(owner, **kwargs)
    assert len(_reservations(board)) == 1
    assert _reservations(board)[0]['required_protocol'] == 2


@pytest.mark.parametrize('result', [
    {'usage_final': True, 'usage_no_turn': False, 'usage': {'cache_read_tokens': 0}},
    {'usage_no_turn': True},
    {'usage': {'cache_read_tokens': 100}},
])
def test_prebegin_result_cannot_downgrade_required_accounting(reservation, result):
    import sqlite3
    owner, kwargs, board, _, _ = reservation
    reserve_admission_worker(owner, **kwargs)
    with connect_closing(board[0]) as conn:
        with pytest.raises(sqlite3.DatabaseError, match='usage required reservation needs cumulative seal'):
            with kb.write_txn(conn):
                kb._append_event(conn, board[1]['task_id'], 'worker_result', result, run_id=board[1]['run_id'])
        with kb.write_txn(conn):
            kb._append_event(conn, board[1]['task_id'], 'worker_result',
                             {'usage': {}, 'usage_final': False, 'usage_no_turn': False}, run_id=board[1]['run_id'])


def test_owner_restart_conserves_unbegun_required_reservation(reservation):
    owner, kwargs, board, adapter, _ = reservation
    scope = reserve_admission_worker(owner, **kwargs)
    live = owner.sessions[scope['session_id']]
    from dataclasses import asdict
    from hermes_state_local import POLICY_PREFIX
    saved = {'session_id': scope['session_id'], 'policy': asdict(adapter.policies[live.source.chat_id])}
    owner.db._execute_write(lambda conn: conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',
                            (POLICY_PREFIX + scope['session_id'], json.dumps(saved))))
    # Actual runtime epoch transition/retirement; successor cannot re-adopt root.
    epoch = rt.begin_runtime_epoch(owner.db, instance_id='successor-owner')
    rt.recover_session_inputs(owner.db, epoch=epoch)
    from gateway.session_usage_recovery import recover_required_usage
    recover_required_usage(owner.db, epoch)
    recover_required_usage(owner.db, epoch)
    with connect_closing(board[0]) as conn:
        rows = conn.execute("SELECT payload FROM task_events WHERE kind='usage_execution_unknown'").fetchall()
        assert len(rows) == 1
        value = json.loads(rows[0][0])
        assert value['execution'] == _reservations(board)[0]['execution']
        assert value['owner_epoch'] == scope['epoch']
        assert value['reason'] == 'owner_epoch_released'
        assert 'usage' not in value and 'usage_final' not in value
        assert not conn.execute("SELECT 1 FROM task_events WHERE kind IN ('usage_execution_started','usage_execution_closed','worker_result')").fetchone()
    assignment = {k: scope[k] for k in ('execution_id', 'session_id', 'generation')}
    from gateway.session_admission import admission_fingerprint
    claim = admission_fingerprint(canonical_target=scope['session_id'],
                                  payload={k: v for k, v in scope.items() if k != 'epoch'} | {'principal': kwargs['principal_id']})
    with pytest.raises(rt.RuntimeStoreError, match='stale_epoch'):
        rt.adopt_worker_execution(owner.db, **assignment, epoch=epoch, adoption_secret=claim)


@pytest.mark.parametrize('operation', ['update', 'delete', 'replace'])
def test_required_intent_cannot_be_erased_to_reenable_legacy_admission(reservation, operation):
    import sqlite3
    owner, kwargs, board, _, _ = reservation
    reserve_admission_worker(owner, **kwargs)
    with connect_closing(board[0]) as conn:
        row = conn.execute("SELECT * FROM task_events WHERE kind='usage_worker_reserved'").fetchone()
        with pytest.raises(sqlite3.DatabaseError, match='usage required intent immutable'):
            if operation == 'delete':
                conn.execute('DELETE FROM task_events WHERE id=?', (row['id'],))
            elif operation == 'update':
                conn.execute("UPDATE task_events SET kind='ordinary' WHERE id=?", (row['id'],))
            else:
                conn.execute("INSERT OR REPLACE INTO task_events(id,task_id,run_id,kind,payload,created_at) VALUES(?,?,?,'ordinary','{}',1)",
                             (row['id'], row['task_id'], row['run_id']))
        assert conn.execute('SELECT payload FROM task_events WHERE id=?', (row['id'],)).fetchone()[0] == row['payload']


def test_required_inventory_does_not_abort_independent_event_gc(reservation):
    owner, kwargs, board, _, _ = reservation
    reserve_admission_worker(owner, **kwargs)
    with connect_closing(board[0]) as conn:
        kb.complete_task(conn, board[1]['task_id'], summary='fixture only')
        conn.execute("UPDATE task_events SET created_at=1 WHERE task_id=?", (board[1]['task_id'],))
        original = [tuple(r) for r in conn.execute('SELECT uid,kind,payload FROM task_events WHERE task_id=? ORDER BY id', (board[1]['task_id'],))]
        # Transient progress is not part of the accounting/custody witness.
        # Retaining a required reservation must not retain these forever.
        with kb.write_txn(conn):
            for kind in ('heartbeat', 'progress'):
                kb._append_event(conn, board[1]['task_id'], kind, {'message': 'transient'}, run_id=board[1]['run_id'])
            conn.execute("UPDATE task_events SET created_at=1 WHERE task_id=? AND kind IN ('heartbeat','progress')", (board[1]['task_id'],))
        neighbor = kb.create_task(conn, title='ordinary gc control', assignee='default')
        kb.claim_task(conn, neighbor)
        kb.complete_task(conn, neighbor, summary='ordinary completed fixture')
        conn.execute('UPDATE task_events SET created_at=1 WHERE task_id=?', (neighbor,))
        assert kb.gc_events(conn, older_than_seconds=1) > 0
        assert not conn.execute('SELECT 1 FROM task_events WHERE task_id=?', (neighbor,)).fetchone()
        assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind IN ('heartbeat','progress')", (board[1]['task_id'],)).fetchone()
        assert original == [tuple(r) for r in conn.execute('SELECT uid,kind,payload FROM task_events WHERE task_id=? ORDER BY id', (board[1]['task_id'],))]


def test_legacy_root_does_not_become_required(reservation):
    owner, kwargs, board, adapter, old = reservation
    live = next(iter(owner.sessions.values()))
    adapter.policies[live.source.chat_id] = old
    reserve_admission_worker(owner, **kwargs)
    assert not _reservations(board)
