"""Cumulative lower-bound publication for unsealed v2 results. [daveey]

Instance counters and session snapshots are not run receipts. This read is under
the result writer's transaction and sums each attributed observation once, never
execution closures plus observations. Exact final issuance is a separate owner
seal path; no amount of observed numeric data enables it here.
"""
from hermes_cli.kanban_usage_journal import records, _requests


def unsealed_fields(conn, context):
    from hermes_state_runtime import RuntimeStoreError
    try:
        return _known_fields(conn, context)
    except RuntimeStoreError as exc:
        _withheld(conn, context, exc.reason)
        return dict(usage={}, usage_final=False, usage_no_turn=False)


def _known_fields(conn, context):
    task, run_id = context['task_id'], context['run_id']
    if conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND "
                    "(kind='usage_execution_started' OR (kind='usage_worker_reserved' AND json_valid(payload) "
                    "AND json_type(payload,'$.required_protocol') IS NOT NULL))",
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


def _candidate_seal(conn, context):
    """Only an already closed successful product can publish a cumulative seal.

    Unmigrated/legacy inventories remain partial, never retroactively assigned.
    """
    task, run_id = context['task_id'], context['run_id']
    row = conn.execute('SELECT status,ended_at FROM task_runs WHERE id=? AND task_id=?', (run_id, task)).fetchone()
    if not row or row[0] != 'done' or row[1] is None or not conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='usage_worker_reserved'",
            (task, run_id)).fetchone():
        return None
    from hermes_cli.kanban_usage_journal import records
    run_uid = conn.execute('SELECT uid FROM task_runs WHERE id=?', (run_id,)).fetchone()[0]
    inventory = records(conn, task, run_id, run_uid)
    starts = {(v['execution_id'], v['generation']) for _, v in inventory if v['action'] == 'begin_execution'}
    closes = {(v['execution_id'], v['generation']) for _, v in inventory if v['action'] == 'close_execution'}
    from hermes_cli.kanban_usage_inventory import reservations
    if not starts or starts != closes or starts != set(reservations(conn, task, run_id, run_uid)):
        return None  # a product result can precede the worker's final accounting close
    from hermes_cli.kanban_usage_seal import publish
    return publish(conn, context)


def sealed_fields(conn, context):
    from hermes_state_runtime import RuntimeStoreError
    try:
        return _candidate_seal(conn, context)
    except RuntimeStoreError as exc:
        # Sealing is not the product/close transaction. An unsealable inventory
        # stays UNKNOWN; never roll back its successful product or gap closure.
        _withheld(conn, context, exc.reason)
        return None


def _withheld(conn, context, reason):
    from hermes_cli import kanban_db as kb
    task, run_id = context['task_id'], context['run_id']
    prior = conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='usage_seal_withheld' "
                         "AND json_extract(payload,'$.reason')=?", (task, run_id, reason)).fetchone()
    if prior is None:
        kb._append_event(conn, task, 'usage_seal_withheld', {'reason': reason}, run_id=run_id)


def finish_result(conn, context):
    """Post-close owner hook: seal and repeat ONLY an actual successful product receipt."""
    import json
    task, run_id = context['task_id'], context['run_id']
    if conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='usage_run_sealed'",
                    (task, run_id)).fetchone():
        return
    row = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='worker_result' ORDER BY id DESC LIMIT 1",
                       (task, run_id)).fetchone()
    value = json.loads(row[0]) if row else {}
    bound = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='worker_bound' ORDER BY id DESC LIMIT 1",
                         (task, run_id)).fetchone()
    identity = json.loads(bound[0]) if bound else {}
    if (value.get('pid'), value.get('claim_lock')) != (identity.get('pid'), context['claim_lock']):
        return
    if type(value.get('exit_code')) is not int or value['exit_code'] != 0 or value.get('continuable'):
        return
    fields = sealed_fields(conn, context)
    if fields is not None:
        from hermes_cli import kanban_db as kb
        kb._append_event(conn, task, 'worker_result', dict(value, **fields), run_id=run_id)
