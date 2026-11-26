"""Two real DBs plus worker outbox: post-auth receipt path, not socket auth. [daveey]"""
import json
import sqlite3

import pytest

from agent.runtime_session_store import RuntimeSessionStore, WorkerPersistenceError
from gateway.session_worker import stamp_worker_receipt
from gateway.session_worker_usage import persist_usage
from hermes_cli.kanban_db_connect import connect_closing
from hermes_state import SessionDB
import hermes_state_runtime as rt
from tests.hermes_cli import test_kanban_usage_journal as journal_tests

running = journal_tests.running


@pytest.fixture
def two_stores(running, tmp_path):
    _, binding, execution = running
    db = SessionDB(db_path=tmp_path / 'runtime.db')
    db.create_session(execution['session_id'], source='kanban')
    epoch = rt.begin_runtime_epoch(db, instance_id='fixture-owner')
    assignment = {key: execution[key] for key in ('execution_id', 'generation', 'session_id')}
    rt.register_worker_execution(db, epoch=epoch, **assignment, kind='compute', adoption_secret='private-fixture')
    adopted = rt.adopt_worker_execution(db, epoch=epoch, **assignment, adoption_secret='private-fixture')
    scope = dict(execution, epoch=epoch, profile_id=str(tmp_path), secret='private-fixture')
    def rpc(method, **params):
        assert method == 'worker.persist'
        if params['operation'] == 'kanban.usage':
            result = persist_usage(db, params, binding)
        else:
            result = rt.mutate_worker_execution(db, **{key: params[key] for key in (
                'epoch', 'execution_id', 'session_id', 'generation', 'sequence', 'operation', 'payload')})
        return stamp_worker_receipt(result, params)
    store = RuntimeSessionStore(rpc, scope, tmp_path / 'outbox', adopted)
    try:
        yield db, store, running
    finally:
        if not store._outbox_owner.closed:
            store.close()
        db.close()


def test_request_ack_names_committed_board_event_and_distinct_runtime_receipt(two_stores):
    db, store, running = two_stores
    begun = store._apply('kanban.usage', {'action': 'begin_execution'})
    request = store._apply('kanban.usage', dict(action='begin_request', adapter='fixture', logical_id=None, coverage='opaque'))
    assert request['request_ordinal'] == 1 and request['protocol'] == 2
    path, _, _ = running
    with connect_closing(path) as conn:
        row = conn.execute('SELECT kind,payload FROM task_events WHERE uid=?', (request['event_uid'],)).fetchone()
        assert row[0] == 'usage_request_started'
        assert json.loads(row[1])['result']['run_uid'] == begun['run_uid']
    with db._read_ctx() as conn:
        assert conn.execute('SELECT count(*) FROM worker_receipts').fetchone()[0] == 2
    assert store.journal['pending'] == []


def test_runtime_commit_failure_retains_board_once_and_replays_without_provider(two_stores):
    db, store, running = two_stores
    store._apply('kanban.usage', {'action': 'begin_execution'})
    db._conn.execute("CREATE TRIGGER reject_fixture_receipt BEFORE INSERT ON worker_receipts BEGIN SELECT RAISE(ABORT,'runtime receipt fixture'); END")
    payload = dict(action='begin_request', adapter='fixture', logical_id=None, coverage='opaque')
    with pytest.raises(sqlite3.IntegrityError, match='runtime receipt fixture'):
        store._apply('kanban.usage', payload)
    assert len(journal_tests.records(running)) == 2
    assert len(store.journal['pending']) == 1
    with db._read_ctx() as conn:
        assert conn.execute('SELECT last_sequence FROM worker_executions').fetchone()[0] == 1
    db._conn.execute('DROP TRIGGER reject_fixture_receipt')
    store.retry_pending()
    assert len(journal_tests.records(running)) == 2
    assert store.journal['pending'] == []
    with db._read_ctx() as conn:
        assert conn.execute('SELECT last_sequence FROM worker_executions').fetchone()[0] == 2


def test_board_failure_cannot_ack_runtime_receipt(two_stores):
    db, store, running = two_stores
    path, _, _ = running
    with connect_closing(path) as conn:
        conn.execute("CREATE TRIGGER reject_fixture_usage BEFORE INSERT ON task_events WHEN NEW.kind LIKE 'usage_%' BEGIN SELECT RAISE(ABORT,'board fixture failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='board fixture failure'):
        store._apply('kanban.usage', {'action': 'begin_execution'})
    assert journal_tests.records(running) == []
    with db._read_ctx() as conn:
        assert conn.execute('SELECT count(*) FROM worker_receipts').fetchone()[0] == 0
    assert len(store.journal['pending']) == 1
    with connect_closing(path) as conn:
        conn.execute('DROP TRIGGER reject_fixture_usage')
    store.retry_pending()
    assert len(journal_tests.records(running)) == 1


def test_runtime_sequence_generation_and_epoch_fail_before_any_board_effect(two_stores):
    db, store, running = two_stores
    _, binding, _ = running
    params = dict(store.scope, sequence=1, operation='kanban.usage', payload={'action': 'begin_execution'})
    for delta, expected in [({'sequence': 2}, 'invalid_params'), ({'generation': 1}, 'stale_generation'), ({'epoch': 0}, 'stale_epoch'), ({'session_id': 'other'}, 'permission_denied')]:
        with pytest.raises(rt.RuntimeStoreError, match=expected):
            persist_usage(db, dict(params, **delta), binding)
        assert journal_tests.records(running) == []
    assert persist_usage(db, params, binding)['protocol'] == 2


def test_post_board_commit_lost_reply_retries_exact_event(two_stores):
    _, store, running = two_stores
    real = store.rpc
    calls = []
    def dropped(method, **params):
        result = real(method, **params)
        calls.append(result)
        if len(calls) == 1:
            raise ConnectionError('fixture reply lost after both commits')
        return result
    store.rpc = dropped
    result = store._apply('kanban.usage', {'action': 'begin_execution'})
    assert len(calls) == 2 and calls[0] == calls[1]
    assert len(journal_tests.records(running)) == 1
    assert result['event_uid'] == calls[0]['event_uid']
    assert store.journal['pending'] == []


def test_reopened_worker_outbox_recovers_board_commit_without_new_request(two_stores):
    db, store, running = two_stores
    store._apply('kanban.usage', {'action': 'begin_execution'})
    db._conn.execute("CREATE TRIGGER reject_fixture_receipt BEFORE INSERT ON worker_receipts BEGIN SELECT RAISE(ABORT,'restart fixture'); END")
    with pytest.raises(sqlite3.IntegrityError, match='restart fixture'):
        store._apply('kanban.usage', dict(action='begin_request', adapter='fixture', logical_id=None, coverage='opaque'))
    scope, rpc, outbox = dict(store.scope), store.rpc, store.path.parent
    with pytest.raises(WorkerPersistenceError, match='restart fixture'):
        store.close()
    db._conn.execute('DROP TRIGGER reject_fixture_receipt')
    adopted = rt.adopt_worker_execution(db, epoch=scope['epoch'], execution_id=scope['execution_id'],
                                       session_id=scope['session_id'], generation=scope['generation'],
                                       adoption_secret='private-fixture')
    reopened = RuntimeSessionStore(rpc, scope, outbox, adopted)
    try:
        assert reopened.journal['pending'] == []
        assert len(journal_tests.records(running)) == 2
        assert reopened._apply('kanban.usage', {'action': 'close_execution'})['exact'] is False
        assert len(journal_tests.records(running)) == 3
    finally:
        reopened.close()
