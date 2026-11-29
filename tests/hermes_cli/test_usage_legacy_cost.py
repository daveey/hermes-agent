"""Malformed legacy costs do not erase counters or settle unknown usage. [daveey]"""
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_usage_accounting import pending, receipts
from tests.hermes_cli import test_kanban_usage_ingress as ingress

legacy_running = ingress.legacy_running


@pytest.mark.parametrize('cost', [10**400, -(10**400), True, '1', float('inf'), float('nan'), 0.125],
                         ids=['huge', 'negative-huge', 'bool', 'string', 'inf', 'nan', 'fractional'])
def test_legacy_cost_validation_preserves_pending_and_known_counters(legacy_running, cost):
    path, binding, _ = legacy_running
    task, rid = binding['task_id'], binding['run_id']
    with connect_closing(path) as conn:
        with kb.write_txn(conn):
            kb._append_event(conn, task, 'worker_result',
                dict(usage=dict(input_tokens=7, cost_usd=cost), usage_final=False, exit_code=1), run_id=rid)
            conn.execute("UPDATE task_runs SET status='released',outcome='released',ended_at=10 WHERE id=?", (rid,))
        observed = receipts(conn, task, [rid])
        expected = dict(input_tokens=7)
        if type(cost) is float and cost == 0.125:
            expected['cost_usd'] = cost
        assert observed == {rid: expected}
        assert pending(conn, task) == [rid]
