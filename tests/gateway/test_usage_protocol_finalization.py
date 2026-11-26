"""Lifecycle closure cannot silently replace cumulative accounting with instance finals."""
import json
from types import SimpleNamespace

import pytest

from gateway.session_kanban import _record_worker_result
from hermes_state_runtime import RuntimeStoreError
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from tests.hermes_cli import test_kanban_usage_journal as journal

running = journal.running


def test_current_execution_closes_after_product_lifecycle_closed_run(running):
    journal.apply(running, 1, 'begin_execution')
    journal.apply(running, 2, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
    path, binding, _ = running
    with connect_closing(path) as conn:
        kb.complete_task(conn, binding['task_id'], summary='product finished')
    # Real model loops make a final response request after the completion tool.
    assert journal.apply(running, 3, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')['request_ordinal'] == 2
    closed = journal.apply(running, 4, 'close_execution')
    assert closed['request_count'] == 2 and closed['exact'] is False
    assert journal.apply(running, 4, 'close_execution') == closed
    with pytest.raises(RuntimeStoreError, match='usage_execution_closed'):
        journal.apply(running, 5, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
    replacement = path, binding, dict(running[2], execution_id='replacement', generation=1)
    with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
        journal.apply(replacement, 1, 'begin_execution')


@pytest.mark.parametrize('status', ['continued', 'released', 'failed'])
def test_revoked_product_run_may_close_but_never_start_another_callback(running, status):
    journal.apply(running, 1, 'begin_execution')
    journal.apply(running, 2, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
    path, binding, _ = running
    with connect_closing(path) as conn, kb.write_txn(conn):
        conn.execute('UPDATE task_runs SET status=?,ended_at=started_at+1 WHERE id=?', (status, binding['run_id']))
    with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
        journal.apply(running, 3, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
    assert journal.apply(running, 3, 'close_execution')['exact'] is False


def test_owner_restart_publishes_only_scoped_lower_bounds(running):
    from gateway.session_kanban_restart import record_restart_interruption
    journal.apply(running, 1, 'begin_execution')
    journal.apply(running, 2, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
    journal.apply(running, 3, 'observe_request', request_ordinal=1,
                  usage={'cache_read_tokens': 700}, terminal=True, complete=False)
    path, binding, _ = running
    record_restart_interruption(SimpleNamespace(kanban_json=json.dumps(binding)))
    with connect_closing(path) as conn:
        payload = json.loads(conn.execute("SELECT payload FROM task_events WHERE kind='worker_result' ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert payload['owner_restart'] is True
    assert payload['usage'] == {'cache_read_tokens': 700}
    assert payload['usage_final'] is False and payload['usage_no_turn'] is False


def test_scoped_results_use_cumulative_distinct_requests_never_instance_final(running):
    journal.apply(running, 1, 'begin_execution')
    journal.apply(running, 2, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
    journal.apply(running, 3, 'observe_request', request_ordinal=1,
                  usage={'cache_read_tokens': 1000}, terminal=True, complete=False)
    journal.apply(running, 4, 'close_execution')
    path, binding, first = running
    successor = path, binding, dict(first, execution_id='successor', generation=1)
    journal.apply(successor, 1, 'begin_execution')
    journal.apply(successor, 2, 'begin_request', adapter='opaque', logical_id=None, coverage='opaque')
    journal.apply(successor, 3, 'observe_request', request_ordinal=1,
                  usage={'cache_read_tokens': 100}, terminal=True, complete=False)
    _record_worker_result(binding, 0, 'success', agent=SimpleNamespace(
        session_input_tokens=1, session_output_tokens=1, session_cache_read_tokens=100,
        session_cache_write_tokens=0))
    with connect_closing(path) as conn:
        result = json.loads(conn.execute("SELECT payload FROM task_events WHERE kind='worker_result' ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert result['usage_final'] is False and result['usage_no_turn'] is False
    assert result['usage'] == {'cache_read_tokens': 1100}
    assert 'usage_seal' not in result
