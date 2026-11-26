"""Real result transaction: complete deltas need a conserved source inventory. [daveey]"""
import json
import os
from types import SimpleNamespace

import pytest

from gateway.session_kanban import _record_worker_result
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from tests.hermes_cli import test_kanban_usage_journal as journal

legacy_running = journal.running


@pytest.fixture
def running(legacy_running):
    path, binding, execution = legacy_running
    execution = dict(execution, pid=os.getpid())
    # The old shared fixture predates managed bootstrap identity. Seed its ONE
    # synthetic bound row as a v2 bound process before the test starts.
    with connect_closing(path) as conn, kb.write_txn(conn):
        row = conn.execute("SELECT id,payload FROM task_events WHERE kind='worker_bound'").fetchone()
        value = dict(json.loads(row[1]), usage_execution=execution)
        conn.execute('UPDATE task_events SET payload=? WHERE id=?', (json.dumps(value), row[0]))
    return path, binding, execution


def complete_execution(scope, cache):
    from hermes_cli.kanban_usage_inventory import reserve
    path, binding, execution = scope
    with connect_closing(path) as conn, kb.write_txn(conn):
        reserve(conn, binding, execution, 1)
    journal.apply(scope, 1, 'begin_execution')
    journal.apply(scope, 2, 'begin_request', adapter='fixture/single-attempt', logical_id=None, coverage='single_attempt')
    journal.apply(scope, 3, 'observe_request', request_ordinal=1,
                  usage=dict(input_tokens=10, output_tokens=2, cache_read_tokens=cache, cache_write_tokens=0),
                  terminal=True, complete=True)
    journal.apply(scope, 4, 'close_execution')


@pytest.mark.parametrize('first,second', [(1000, 1000), (2000, 100)])
def test_successful_result_seals_full_run_not_latest_instance(running, first, second):
    path, binding, execution = running
    execution = dict(execution, pid=os.getpid())
    scope = path, binding, execution
    complete_execution(scope, first)
    complete_execution((path, binding, dict(execution, execution_id='successor', generation=1)), second)
    with connect_closing(path) as conn:
        kb.complete_task(conn, binding['task_id'], summary='successful product')
    _record_worker_result(binding, 0, 'success', agent=SimpleNamespace(
        session_input_tokens=1, session_output_tokens=1, session_cache_read_tokens=second, session_cache_write_tokens=0))
    with connect_closing(path) as conn:
        rows = conn.execute("SELECT kind,payload FROM task_events WHERE kind IN ('usage_run_sealed','worker_result') ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ['usage_run_sealed', 'worker_result']
    result = json.loads(rows[-1][1])
    assert result['usage_final'] is True
    assert result['usage']['cache_read_tokens'] == first + second
    assert result['usage']['input_tokens'] == 20
    assert result['usage_seal'] == json.loads(rows[0][1])
    from hermes_cli.kanban_usage_accounting import pending
    with connect_closing(path) as conn:
        assert pending(conn, binding['task_id']) == []


def _finish(scope, code=0):
    path, binding, _ = scope
    with connect_closing(path) as conn:
        kb.complete_task(conn, binding['task_id'], summary='product closed')
    _record_worker_result(binding, code, 'actual outcome')


def _events(scope, kind):
    with connect_closing(scope[0]) as conn:
        return [json.loads(r[0]) for r in conn.execute('SELECT payload FROM task_events WHERE kind=? ORDER BY id', (kind,))]


@pytest.mark.parametrize('gap', ['unstarted_reservation', 'unclosed', 'opaque', 'legacy_bound'])
def test_incomplete_inventory_never_certifies_success(running, gap):
    path, binding, execution = running
    complete_execution(running, 1000)
    from hermes_cli.kanban_usage_inventory import reserve
    other = dict(execution, execution_id='missing-predecessor', generation=2)
    if gap in ('unstarted_reservation', 'unclosed'):
        with connect_closing(path) as conn, kb.write_txn(conn):
            reserve(conn, binding, other, 2)
        if gap == 'unclosed':
            journal.apply((path, binding, other), 1, 'begin_execution')
    elif gap == 'opaque':
        with connect_closing(path) as conn, kb.write_txn(conn):
            reserve(conn, binding, other, 2)
        scope = path, binding, other
        journal.apply(scope, 1, 'begin_execution')
        journal.apply(scope, 2, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
        journal.apply(scope, 3, 'close_execution')
    else:
        with connect_closing(path) as conn, kb.write_txn(conn):
            kb._append_event(conn, binding['task_id'], 'worker_bound', {'pid': 1, 'claim_lock': binding['claim_lock']}, run_id=binding['run_id'])
            kb._append_event(conn, binding['task_id'], 'worker_bound', dict(pid=os.getpid(), claim_lock=binding['claim_lock'], usage_execution=execution), run_id=binding['run_id'])
    _finish(running)
    assert _events(running, 'worker_result')[-1]['usage_final'] is False
    from hermes_cli.kanban_usage_accounting import pending
    with connect_closing(path) as conn:
        assert pending(conn, binding['task_id']) == [binding['run_id']]


def test_unknown_epoch_cannot_become_exact_after_late_empty_close(running):
    from gateway.session_usage_recovery import _recover_board
    from hermes_cli.kanban_usage_inventory import reserve
    path, original, execution = running
    binding = dict(original, usage_protocol=2)
    execution = dict(execution, execution_id='admission-worker:lost-owner')
    scope = path, binding, execution
    with connect_closing(path) as conn, kb.write_txn(conn):
        # Match the actual product binding to this fixture execution.
        row = conn.execute("SELECT id,payload FROM task_events WHERE kind='worker_bound'").fetchone()
        conn.execute('UPDATE task_events SET payload=? WHERE id=?',
                     (json.dumps(dict(json.loads(row[1]), usage_execution=execution)), row[0]))
        reserve(conn, binding, execution, 1)
    journal.apply(scope, 1, 'begin_execution')
    journal.apply(scope, 2, 'begin_request', adapter='single', logical_id=None, coverage='single_attempt')
    journal.apply(scope, 3, 'observe_request', request_ordinal=1,
                  usage=dict(input_tokens=10, output_tokens=2, cache_read_tokens=77, cache_write_tokens=0),
                  terminal=True, complete=True)
    _recover_board(binding, execution['session_id'], 2)
    # A late stored close is not authority to erase the epoch's durable UNKNOWN.
    journal.apply(scope, 4, 'close_execution')
    _finish(scope)
    result = _events(scope, 'worker_result')[-1]
    assert result['usage_final'] is False and result['usage_no_turn'] is False
    assert result['usage']['cache_read_tokens'] == 77
    assert any(v['kind'] == 'usage_execution_unknown' for v in result['usage_seal']['bindings'])


def test_result_before_close_finalizes_only_after_owner_close_and_replays_once(running):
    from hermes_cli.kanban_usage_inventory import reserve
    from gateway.session_worker_usage import _board_first
    path, binding, execution = running
    with connect_closing(path) as conn, kb.write_txn(conn):
        reserve(conn, binding, execution, 1)
    journal.apply(running, 1, 'begin_execution')
    _finish(running)
    assert not _events(running, 'usage_run_sealed')
    assert _events(running, 'worker_result')[-1]['usage_final'] is False
    params = dict(binding=binding, execution=execution, sequence=2, payload={'action': 'close_execution'})
    first = _board_first(None, None, None, params.pop('payload'), **params)
    assert first['exact'] is True
    _board_first(None, None, None, {'action': 'close_execution'}, **params)
    assert len(_events(running, 'usage_run_sealed')) == 1
    results = _events(running, 'worker_result')
    assert len(results) == 2 and results[-1]['usage_final'] is True
    assert results[-1]['usage'] == dict.fromkeys(journal.journal.COUNTERS, 0)


@pytest.mark.parametrize('code', [1, 75, 76, 130])
def test_failed_product_outcome_is_never_rewritten(running, code):
    complete_execution(running, 1000)
    _finish(running, code)
    from hermes_cli.kanban_usage_result import finish_result
    with connect_closing(running[0]) as conn, kb.write_txn(conn):
        finish_result(conn, running[1])
    results = _events(running, 'worker_result')
    assert len(results) == 1 and results[0]['exit_code'] == code
    assert results[0]['usage_final'] is False
    assert not _events(running, 'usage_run_sealed')


def test_seal_and_summary_transaction_abort_publishes_neither(running, monkeypatch):
    complete_execution(running, 1000)
    with connect_closing(running[0]) as conn:
        kb.complete_task(conn, running[1]['task_id'], summary='product complete')
    original = kb._append_event
    def fail_summary(conn, task, kind, payload=None, **kwargs):
        original(conn, task, kind, payload, **kwargs)
        if kind == 'worker_result':
            raise RuntimeError('crash before commit')
    monkeypatch.setattr(kb, '_append_event', fail_summary)
    with pytest.raises(RuntimeError, match='crash before commit'):
        _record_worker_result(running[1], 0, 'product success')
    assert not _events(running, 'usage_run_sealed')
    assert not _events(running, 'worker_result')
    monkeypatch.setattr(kb, '_append_event', original)
    _record_worker_result(running[1], 0, 'product success')
    assert _events(running, 'worker_result')[-1]['usage_final'] is True


def test_size_refusal_retains_product_receipt_and_unknown(running, monkeypatch):
    from hermes_cli import kanban_usage_seal as seal
    complete_execution(running, 1000)
    monkeypatch.setattr(seal, 'MAX_SEAL_BYTES', 100)
    _finish(running)
    assert _events(running, 'worker_result')[-1]['usage_final'] is False
    assert _events(running, 'usage_seal_withheld') == [{'reason': 'usage_seal_too_large'}]
    assert not _events(running, 'usage_run_sealed')


def test_unvalidated_summary_or_different_total_never_gets_source_sql_authority(running):
    import sqlite3
    complete_execution(running, 1000)
    _finish(running)
    result = _events(running, 'worker_result')[-1]
    result['usage']['cache_read_tokens'] = 1
    with connect_closing(running[0]) as conn:
        with pytest.raises(sqlite3.IntegrityError, match='usage cumulative seal required'):
            with kb.write_txn(conn):
                kb._append_event(conn, running[1]['task_id'], 'worker_result', result, run_id=running[1]['run_id'])


def test_source_seal_is_not_remote_ingress_authority_even_with_applying_flag(running):
    import sqlite3
    complete_execution(running, 1000)
    _finish(running)
    result = _events(running, 'worker_result')[-1]
    with connect_closing(running[0]) as conn:
        origin = conn.execute('SELECT gateway_id FROM kanban_sync_state').fetchone()[0]
        with kb.write_txn(conn):
            conn.execute("UPDATE kanban_sync_state SET gateway_id='other-receiver',applying=1")
        with pytest.raises(sqlite3.IntegrityError, match='usage cumulative seal required'):
            with kb.write_txn(conn):
                from hermes_cli.kanban_db_sync import uuid7
                conn.execute('INSERT INTO task_events(uid,task_id,run_id,kind,payload,origin_gateway,created_at) '
                             "VALUES (?,?,?,'worker_result',?,?,0)",
                             (uuid7(), running[1]['task_id'], running[1]['run_id'], json.dumps(result), origin))


def test_late_conflicting_detail_makes_previously_good_run_pending(running):
    from hermes_cli.kanban_usage_accounting import pending
    complete_execution(running, 1000)
    _finish(running)
    with connect_closing(running[0]) as conn:
        assert pending(conn, running[1]['task_id']) == []
        with kb.write_txn(conn):
            kb._append_event(conn, running[1]['task_id'], 'usage_request_started', {'unaccounted': True}, run_id=running[1]['run_id'])
        assert pending(conn, running[1]['task_id']) == [running[1]['run_id']]

