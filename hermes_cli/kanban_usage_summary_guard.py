"""Closed-by-default true-summary INSERT guard; source validation only. [daveey]"""
import json
import sqlite3

from hermes_cli.kanban_usage_journal import _origin
from hermes_cli.kanban_usage_seal import build, validate
from hermes_state_runtime import RuntimeStoreError


def source_authorized(conn, uid, task, run_id, kind, raw, origin):
    """Source reconstruction or ONE exact authenticated imported row, never a SQL flag."""
    from hermes_cli.kanban_usage_ingress import authorized
    if authorized(conn, uid, task, run_id, kind, raw, origin):
        return 1
    try:
        value = json.loads(raw)
        seal = validate(value['usage_seal'])
        if (kind != 'worker_result' or origin not in (None, '', _origin(conn))
                or seal['owner_gateway'] != _origin(conn) or seal['task_id'] != task
                or seal['exact'] is not True or value.get('usage_final') is not True
                or type(value.get('exit_code')) is not int or value['exit_code'] != 0
                or value.get('continuable') or value.get('usage') != seal['usage']
                or seal['closure']['status'] != 'done'):
            return 0
        context = dict(task_id=task, run_id=run_id, claim_lock=seal['claim_lock'])
        if value.get('claim_lock') != seal['claim_lock'] or build(conn, context) != seal:
            return 0
        rows = conn.execute("SELECT payload,origin_gateway FROM task_events WHERE task_id=? AND run_id=? AND kind='usage_run_sealed'",
                            (task, run_id)).fetchall()
        bound = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='worker_bound' ORDER BY id DESC LIMIT 1",
                             (task, run_id)).fetchone()
        return int(len(rows) == 1 and json.loads(rows[0][0]) == seal
                   and (rows[0][1] or _origin(conn)) == _origin(conn)
                   and bound is not None and value.get('pid') == json.loads(bound[0]).get('pid'))
    except (KeyError, TypeError, ValueError, sqlite3.Error, RuntimeStoreError):
        return 0
