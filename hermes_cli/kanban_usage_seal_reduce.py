"""Validate full seal carriers against every arrived detail; never sum carriers. [daveey]"""
import json

from hermes_cli.kanban_usage_journal import KINDS, _origin
from hermes_cli.kanban_usage_seal import validate
from hermes_state_runtime import RuntimeStoreError


def _sealed(conn, task, rid):
    row = conn.execute('SELECT uid,claim_lock,status,started_at,ended_at FROM task_runs WHERE task_id=? AND id=?', (task, rid)).fetchone()
    carriers, summaries, details = [], [], []
    for uid, kind, raw, origin in conn.execute(
            'SELECT uid,kind,payload,origin_gateway FROM task_events WHERE task_id=? AND run_id=?', (task, rid)):
        value = json.loads(raw) if raw else {}
        if kind == 'usage_run_sealed':
            carriers.append((validate(value), origin))
        elif kind == 'worker_result' and 'usage_seal' in value:
            seal = validate(value['usage_seal'])
            carriers.append((seal, origin))
            if (value.get('usage_final') is True and type(value.get('exit_code')) is int
                    and value['exit_code'] == 0 and not value.get('continuable') and value.get('usage') == seal['usage']
                    and value.get('claim_lock') == seal['claim_lock']):
                summaries.append(seal['root_digest'])
        elif kind in (*KINDS.values(), 'usage_worker_reserved', 'usage_execution_unknown', 'worker_bound', 'owner_admitted'):
            details.append((uid, kind, value, origin))
    if not carriers:
        return False
    seal = carriers[0][0]
    # claim_lock is machine-local, not transported. Authenticated matching
    # worker_bound details supply the remote claim identity below.
    if (not row or row[0] != seal['run_uid'] or row[1] not in (None, seal['claim_lock']) or seal['task_id'] != task
            or dict(status=row[2], started_at=row[3], ended_at=row[4]) != seal['closure']
            or row[2] != 'done' or not seal['exact'] or not summaries
            or set(summaries) != {seal['root_digest']}):
        return False
    if any(candidate != seal or (origin or _origin(conn)) != seal['owner_gateway'] for candidate, origin in carriers):
        return False
    expected = {uid: (KINDS[value['action']], value) for uid, value in seal['records']}
    expected.update({r['event_uid']: ('usage_worker_reserved', {k: v for k, v in r.items() if k != 'event_uid'}) for r in seal['reservations']})
    expected.update({r['uid']: (r['kind'], r['payload']) for r in seal['bindings']})
    if len(expected) != len(seal['records']) + len(seal['reservations']) + len(seal['bindings']):
        return False
    if not any(kind == 'worker_bound' for _, kind, _, _ in details):
        return False
    return all(expected.get(uid) == (kind, value) and (origin or _origin(conn)) == seal['owner_gateway']
               for uid, kind, value, origin in details)


def filter_settled(conn, task, good):
    """Legacy rows stay unchanged; any v2 evidence requires conserved full-run proof."""
    scoped = {r[0] for r in conn.execute(
        "SELECT DISTINCT run_id FROM task_events WHERE task_id=? AND (kind IN "
        "('usage_execution_started','usage_run_sealed') OR "
        "(kind='usage_worker_reserved' AND json_valid(payload) AND json_type(payload,'$.required_protocol') IS NOT NULL) OR (kind='worker_result' AND json_valid(payload) "
        "AND json_type(payload,'$.usage_seal') IS NOT NULL))", (task,))}
    for rid in good & scoped:
        try:
            accepted = _sealed(conn, task, rid)
        except (ValueError, TypeError, KeyError, IndexError, RuntimeStoreError):
            accepted = False
        if not accepted:
            good.discard(rid)
    return good
