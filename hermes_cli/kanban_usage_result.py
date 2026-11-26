"""Cumulative lower-bound publication for unsealed v2 results. [daveey]

Instance counters and session snapshots are not run receipts. This read is under
the result writer's transaction and sums each attributed observation once, never
execution closures plus observations. Exact final issuance is a separate owner
seal path; no amount of observed numeric data enables it here.
"""
from hermes_cli.kanban_usage_journal import records, _requests


def unsealed_fields(conn, context):
    task, run_id = context['task_id'], context['run_id']
    if conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='usage_execution_started'",
                    (task, run_id)).fetchone() is None:
        return None
    run_uid = conn.execute('SELECT uid FROM task_runs WHERE id=? AND task_id=?', (run_id, task)).fetchone()[0]
    inventory = records(conn, task, run_id, run_uid)
    groups = {}
    for uid, value in inventory:
        groups.setdefault((value['execution_id'], value['generation']), []).append((uid, value))
    usage = {}
    for group in groups.values():
        for request in _requests(group):
            observation = request['observation']
            if observation is not None:
                for key, value in observation['payload']['usage'].items():
                    usage[key] = usage.get(key, 0) + value
    return dict(usage=usage, usage_final=False, usage_no_turn=False)
