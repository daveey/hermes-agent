"""Real board writer/reopen operation journal; not managed-owner integration. [daveey]"""
import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli import kanban_usage_journal as journal
from hermes_state_runtime import RuntimeStoreError
from tests.gateway.test_kanban_result_exit import _bound_claim


@pytest.fixture
def running(tmp_path, monkeypatch):
    path, binding = _bound_claim(tmp_path, monkeypatch)
    (tmp_path / 'config.yaml').write_text('kanban:\n  sync:\n    enabled: true\n')
    execution = dict(execution_id='authenticated-execution', generation=0, session_id='owner-session', pid=123, birth=456.0)
    from hermes_cli.kanban_sync_client import ensure_identity
    from hermes_cli import kanban_db_sync as sync
    with connect_closing(path) as conn:
        sync.install_or_remove(conn, str(path))
        ensure_identity(conn, 'default', 'fixture-owner')
    with connect_closing(path) as conn, kb.write_txn(conn):
        kb._append_event(conn, binding['task_id'], 'owner_admitted', dict(session_id=execution['session_id']), run_id=binding['run_id'])
    return path, binding, execution


def apply(running, seq, action, **payload):
    path, binding, execution = running
    with connect_closing(path) as conn, kb.write_txn(conn):
        return journal.apply(conn, binding=binding, execution=execution, sequence=seq, payload=dict(action=action, **payload))


def records(running):
    path, binding, _ = running
    with connect_closing(path) as conn:
        return [json.loads(r[0]) for r in conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind LIKE 'usage_%' ORDER BY id", (binding['task_id'],))]


@pytest.mark.parametrize('bad', [10**400, -(10**400), float('inf'), float('-inf'), float('nan'), True, '1'])
def test_invalid_numeric_observation_is_typed_and_atomic(running, bad):
    apply(running, 1, 'begin_execution')
    apply(running, 2, 'begin_request', adapter='fixture/single-attempt', logical_id=None, coverage='single_attempt')
    before = records(running)
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        apply(running, 3, 'observe_request', request_ordinal=1,
              usage={'cost_usd': bad}, terminal=False, complete=False)
    assert records(running) == before
    observed = apply(running, 3, 'observe_request', request_ordinal=1,
                     usage={'cost_usd': 0.125}, terminal=False, complete=False)
    assert observed['protocol'] == 2
    assert records(running)[-1]['payload']['usage'] == {'cost_usd': 0.125}


@pytest.mark.parametrize('bad', [10**400, -(10**400), float('inf'), float('-inf'), float('nan'), True, '1'])
def test_invalid_execution_birth_is_typed_and_atomic(running, bad):
    path, binding, execution = running
    with connect_closing(path) as conn, kb.write_txn(conn):
        with pytest.raises(RuntimeStoreError, match='invalid_params'):
            journal.apply(conn, binding=binding, execution=dict(execution, birth=bad),
                          sequence=1, payload=dict(action='begin_execution'))
    assert records(running) == []
    assert apply(running, 1, 'begin_execution')['protocol'] == 2


def test_board_commit_is_replayed_exactly_after_reopen(running):
    first = apply(running, 1, 'begin_execution')
    assert first['protocol'] == 2
    assert first['execution_index'] == 1
    assert apply(running, 1, 'begin_execution') == first
    req = apply(running, 2, 'begin_request', adapter='fixture/single-attempt', logical_id='logical', coverage='single_attempt')
    assert req['request_ordinal'] == 1
    assert apply(running, 2, 'begin_request', adapter='fixture/single-attempt', logical_id='logical', coverage='single_attempt') == req
    assert len(records(running)) == 2
    with pytest.raises(RuntimeStoreError, match='usage_operation_conflict'):
        apply(running, 2, 'begin_request', adapter='changed', logical_id='logical', coverage='single_attempt')
    assert len(records(running)) == 2


def test_unknown_requests_survive_reopen_and_close(running):
    apply(running, 1, 'begin_execution')
    apply(running, 2, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
    apply(running, 3, 'begin_request', adapter='fixture/single-attempt', logical_id=None, coverage='single_attempt')
    usage = dict(input_tokens=10, output_tokens=2, cache_read_tokens=1000, cache_write_tokens=0)
    apply(running, 4, 'observe_request', request_ordinal=2, usage=usage, terminal=True, complete=True)
    closed = apply(running, 5, 'close_execution')
    assert closed['request_count'] == 2
    assert closed['exact'] is False
    assert closed['usage'] == usage
    assert apply(running, 5, 'close_execution') == closed
    with pytest.raises(RuntimeStoreError, match='usage_execution_closed'):
        apply(running, 6, 'begin_request', adapter='fixture/single-attempt', logical_id=None, coverage='single_attempt')
    assert records(running)[-1]['requests'][0]['observation'] is None


@pytest.mark.parametrize('invalid', [dict(complete=True, terminal=False), dict(usage={'input_tokens': 0}), dict(usage={'input_tokens': True}), dict(request_ordinal=2)])
def test_incomplete_or_opaque_cannot_be_declared_exact(running, invalid):
    apply(running, 1, 'begin_execution')
    apply(running, 2, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
    payload = dict(request_ordinal=1, usage=dict(input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0), terminal=True, complete=True)
    payload.update(invalid)
    with pytest.raises(RuntimeStoreError):
        apply(running, 3, 'observe_request', **payload)
    assert len(records(running)) == 2


def test_partial_observation_records_only_evidenced_fields(running):
    apply(running, 1, 'begin_execution')
    apply(running, 2, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
    apply(running, 3, 'observe_request', request_ordinal=1, usage={'cache_read_tokens': 77}, terminal=False, complete=False)
    closed = apply(running, 4, 'close_execution')
    assert closed['usage'] == {'cache_read_tokens': 77}
    assert closed['exact'] is False


def test_two_execution_inventory_is_chained_not_max_or_latest(running):
    apply(running, 1, 'begin_execution')
    first = apply(running, 2, 'close_execution')
    path, binding, execution = running
    successor = path, binding, dict(execution, execution_id='successor', generation=1)
    started = apply(successor, 1, 'begin_execution')
    assert started['execution_index'] == 2
    history = records(running)
    assert history[-1]['predecessor'] == history[0]['record_digest']
    assert first['exact'] is True and first['request_count'] == 0


def test_source_abort_leaves_no_journal_ack_and_same_key_can_retry(running):
    path, binding, execution = running
    with connect_closing(path) as conn:
        with pytest.raises(RuntimeError, match='crash before commit'):
            with kb.write_txn(conn):
                journal.apply(conn, binding=binding, execution=execution, sequence=1, payload={'action': 'begin_execution'})
                raise RuntimeError('crash before commit')
    assert records(running) == []
    assert apply(running, 1, 'begin_execution')['execution_index'] == 1


def test_scope_and_sequence_cannot_be_selected_in_wire(running):
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        apply(running, 1, 'begin_execution', task_id='other')
    with pytest.raises(RuntimeStoreError, match='usage_execution_missing'):
        apply(running, 1, 'close_execution')
    path, binding, execution = running
    with connect_closing(path) as conn:
        with pytest.raises(RuntimeStoreError, match='usage_writer_required'):
            journal.apply(conn, binding=binding, execution=execution, sequence=1, payload={'action': 'begin_execution'})


def test_new_execution_on_closed_run_refuses_but_committed_replay_survives(running):
    original = apply(running, 1, 'begin_execution')
    path, binding, execution = running
    with connect_closing(path) as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET status='released',ended_at=started_at+1 WHERE id=?", (binding['run_id'],))
    assert apply(running, 1, 'begin_execution') == original
    with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
        apply((path, binding, dict(execution, execution_id='late')), 1, 'begin_execution')
