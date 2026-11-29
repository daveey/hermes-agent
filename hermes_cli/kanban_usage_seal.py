"""Bounded self-contained source seals, conserved over owner reservations. [daveey]

This is not an ingress credential: remote writers still require authenticated
source custody and exact-row context. Unknown reservations never imply no work.
"""
import json

from hermes_cli.kanban_selfwork_local_source import digest
from hermes_cli import kanban_usage_journal as journal
from hermes_cli.kanban_usage_inventory import reservations
from hermes_state_runtime import RuntimeStoreError

MAX_SEAL_BYTES = 262144


def _validate_records(values, run_uid, claim_lock):
    inventory, keys, sequences = [], set(), {}
    for uid, value in values:
        action = journal._payload(value['payload'])
        execution = value['execution']
        journal.validate_execution(execution)
        key = execution['execution_id'], execution['generation']
        own = [(u, v) for u, v in inventory if (v['execution_id'], v['generation']) == key]
        if (not journal._text(uid) or uid in keys or type(value['sequence']) is not int
                or value['sequence'] <= sequences.get(key, 0)):
            journal._refuse('usage_seal_inventory_invalid')
        effect = journal._effect(inventory, own, action, value['payload'], execution)
        result = dict(protocol=2, run_uid=run_uid, **{k: effect[k] for k in (
            'execution_index', 'request_ordinal', 'request_count', 'usage', 'exact') if k in effect})
        expected = dict(version=2, run_uid=run_uid, claim_lock=claim_lock, execution=execution,
                        execution_id=execution['execution_id'], generation=execution['generation'],
                        sequence=value['sequence'], action=action, payload=value['payload'], result=result, **effect)
        expected['record_digest'] = digest(expected)
        if value != expected:
            journal._refuse('usage_seal_inventory_invalid')
        keys.add(uid)
        sequences[key] = value['sequence']
        inventory.append((uid, value))
    return inventory


def _reduce(seal):
    inventory = _validate_records(seal['records'], seal['run_uid'], seal['claim_lock'])
    groups, reserved, totals, exact = {}, {}, {}, True
    for reservation in seal['reservations']:
        execution = reservation['execution']
        journal.validate_execution(execution)
        key = execution['execution_id'], execution['generation']
        if (set(reservation) - {'required_protocol'} != {'event_uid', 'version', 'run_uid', 'claim_lock', 'execution', 'owner_epoch', 'record_digest'}
                or ('required_protocol' in reservation and (type(reservation['required_protocol']) is not int or reservation['required_protocol'] != 2))
                or key in reserved or not journal._text(reservation['event_uid'])
                or reservation['run_uid'] != seal['run_uid'] or reservation['claim_lock'] != seal['claim_lock']
                or reservation['version'] != 2 or type(reservation['owner_epoch']) is not int
                or reservation['owner_epoch'] < 1 or reservation['record_digest'] != digest({
                    k: v for k, v in reservation.items() if k not in ('record_digest', 'event_uid')})):
            journal._refuse('usage_seal_reservation_invalid')
        reserved[key] = reservation
    if not reserved:
        journal._refuse('usage_seal_reservation_missing')
    for uid, value in inventory:
        key = value['execution_id'], value['generation']
        if key not in reserved or reserved[key]['execution'] != value['execution']:
            journal._refuse('usage_seal_reservation_missing')
        groups.setdefault(key, []).append((uid, value))
    for key in reserved:
        own = groups.get(key, [])
        closed = bool(own) and own[-1][1]['action'] == 'close_execution'
        exact = exact and closed
        for request in journal._requests(own):
            observation = request['observation']
            exact = exact and observation is not None and observation['payload']['complete']
            for name, value in (observation['payload']['usage'] if observation else {}).items():
                totals[name] = totals.get(name, 0) + value
    # Every actual admitted/rebound product process must be accounted for. A
    # journal-only successor cannot conceal a pre-v2 or killed predecessor.
    sessions = {r['execution']['session_id'] for r in reserved.values()}
    pids = {r['execution']['pid'] for r in reserved.values()}
    kinds = set()
    for evidence in seal['bindings']:
        if (not isinstance(evidence, dict) or set(evidence) != {'uid', 'kind', 'payload'}
                or not isinstance(evidence['payload'], dict)):
            journal._refuse('usage_seal_binding_invalid')
        kinds.add(evidence['kind'])
        if not journal._text(evidence['uid']):
            journal._refuse('usage_seal_binding_invalid')
        if evidence['kind'] == 'owner_admitted':
            exact = exact and evidence['payload'].get('session_id') in sessions
        elif evidence['kind'] == 'worker_bound':
            exact = exact and evidence['payload'].get('pid') in pids
            identity = evidence['payload'].get('usage_execution')
            exact = exact and any(identity == r['execution'] for r in reserved.values())
            if evidence['payload'].get('claim_lock') != seal['claim_lock']:
                journal._refuse('usage_seal_binding_invalid')
        elif evidence['kind'] == 'usage_execution_unknown':
            value = evidence['payload']
            reservation = next((r for r in reserved.values() if r['event_uid'] == value.get('reservation_uid')), None)
            if (reservation is None or any(value.get(k) != reservation[k] for k in (
                    'version', 'run_uid', 'claim_lock', 'execution', 'owner_epoch'))
                    or value.get('reason') != 'owner_epoch_released' or value.get('record_digest') != digest({
                        k: v for k, v in value.items() if k != 'record_digest'})):
                journal._refuse('usage_seal_unknown_invalid')
            exact = False
        else:
            journal._refuse('usage_seal_binding_invalid')
    exact = exact and kinds == {'owner_admitted', 'worker_bound'}
    if exact:
        for key in journal.COUNTERS:
            totals.setdefault(key, 0)  # ALL closed, explicit empty request inventories
    return totals, bool(exact)


def validate(seal):
    """Validate entire embedded inventory, independent of detail-page arrival order."""
    try:
        fields = {'version', 'task_id', 'run_uid', 'claim_lock', 'owner_gateway', 'genesis', 'closure',
                  'reservations', 'records', 'bindings', 'usage', 'exact', 'root_digest'}
        if len(json.dumps(seal, ensure_ascii=False).encode()) > MAX_SEAL_BYTES:
            journal._refuse('usage_seal_too_large')
        if (not isinstance(seal, dict) or set(seal) != fields or type(seal['version']) is not int or seal['version'] != 2
                or not all(journal._text(seal[k]) for k in ('task_id', 'run_uid', 'claim_lock', 'owner_gateway'))
                or seal['genesis'] != digest([seal['run_uid'], seal['claim_lock'], seal['owner_gateway']])
                or seal['root_digest'] != digest({k: v for k, v in seal.items() if k != 'root_digest'})):
            journal._refuse('usage_seal_invalid')
        closure = seal['closure']
        if (set(closure) != {'status', 'started_at', 'ended_at'} or closure['status'] == 'running'
                or type(closure['started_at']) is not int or type(closure['ended_at']) is not int
                or closure['ended_at'] < closure['started_at']):
            journal._refuse('usage_seal_closure_invalid')
        usage, exact = _reduce(seal)
        if seal['usage'] != usage or type(seal['exact']) is not bool or seal['exact'] != exact:
            journal._refuse('usage_seal_total_invalid')
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        if isinstance(exc, RuntimeStoreError):
            raise
        raise RuntimeStoreError('usage_seal_invalid') from exc
    return seal


def build(conn, context):
    """Reconstruct under the source board writer, never from current worker/session counters."""
    if not conn.in_transaction:
        journal._refuse('usage_writer_required')
    task, run_id = context['task_id'], context['run_id']
    row = conn.execute('SELECT uid,claim_lock,status,started_at,ended_at FROM task_runs WHERE id=? AND task_id=?',
                       (run_id, task)).fetchone()
    if not row or not row[0] or row[1] != context['claim_lock'] or row[2] == 'running' or row[4] is None:
        journal._refuse('usage_seal_run_open')
    values = journal.records(conn, task, run_id, row[0])
    bindings = []
    origin = journal._origin(conn)
    for uid, kind, raw, source in conn.execute(
            "SELECT uid,kind,payload,origin_gateway FROM task_events WHERE task_id=? AND run_id=? "
            "AND kind IN ('worker_bound','owner_admitted','usage_execution_unknown') ORDER BY id", (task, run_id)):
        if (source or origin) != origin:
            journal._refuse('usage_seal_binding_invalid')
        bindings.append(dict(uid=uid, kind=kind, payload=json.loads(raw)))
    seal = dict(version=2, task_id=task, run_uid=row[0], claim_lock=row[1], owner_gateway=origin,
                genesis=digest([row[0], row[1], origin]), closure=dict(status=row[2], started_at=row[3], ended_at=row[4]),
                reservations=list(reservations(conn, task, run_id, row[0]).values()), records=[[uid, value] for uid, value in values], bindings=bindings)
    seal['usage'], seal['exact'] = _reduce(seal)
    seal['root_digest'] = digest(seal)
    return validate(seal)


def publish(conn, context):
    """Seal FIRST inside the source result transaction. No successful outcome invented."""
    seal = build(conn, context)
    old = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='usage_run_sealed'",
                       (context['task_id'], context['run_id'])).fetchall()
    if old:
        if len(old) != 1 or json.loads(old[0][0]) != seal:
            journal._refuse('usage_seal_conflict')
    else:
        from hermes_cli import kanban_db as kb
        kb._append_event(conn, context['task_id'], 'usage_run_sealed', seal, run_id=context['run_id'])
    return dict(usage=seal['usage'], usage_final=seal['exact'], usage_no_turn=False, usage_seal=seal)
