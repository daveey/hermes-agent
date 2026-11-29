"""Exact imported-row validation after authenticated sync, not a wire-JSON API. [daveey]"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
import json
import time

from hermes_cli.kanban_selfwork_local_source import encoded, digest
from hermes_cli.kanban_usage_journal import KINDS, finite_number
from hermes_cli.kanban_usage_seal import validate

from hermes_state_runtime import RuntimeStoreError

_CONTEXT = ContextVar('usage_exact_ingress', default=None)
KINDS_V2 = {*KINDS.values(), 'usage_worker_reserved', 'usage_execution_unknown', 'usage_run_sealed'}


def authorized(conn, *row):
    context = _CONTEXT.get()
    return conn.in_transaction and context is not None and context[0] is conn and context[1] == row


def _payload(raw):
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        raise ValueError('usage_payload_invalid')
    return value


def _identity(task, run_uid, kind, payload, origin):
    return digest([task, run_uid, kind, _payload(payload), origin])


def _has_seal(raw):
    try:
        return 'usage_seal' in _payload(raw)
    except (ValueError, TypeError, RecursionError):
        # Legacy rows are opaque to this projection, even on redelivery.
        return False


def _candidate(conn, change):
    if change.table != 'task_events':
        return False
    if change.fields.get('kind') in KINDS_V2:
        return True
    if change.fields.get('kind') == 'worker_result' and conn.execute(
            "SELECT 1 FROM task_events e JOIN task_runs r ON r.id=e.run_id WHERE r.uid=? "
            "AND (e.kind IN ('usage_execution_started','usage_run_sealed','usage_execution_unknown') "
            "OR (e.kind='usage_worker_reserved' AND json_valid(e.payload) "
            "AND json_extract(e.payload,'$.required_protocol')=2)) LIMIT 1", (change.fields.get('run_uid'),)).fetchone():
        return True
    if change.fields.get('kind') in ('worker_bound', 'owner_admitted') and conn.execute(
            "SELECT 1 FROM task_events e JOIN task_runs r ON r.id=e.run_id WHERE r.uid=? "
            "AND (e.kind='usage_run_sealed' OR (e.kind='worker_result' AND json_valid(e.payload) "
            "AND json_type(e.payload,'$.usage_seal')='object')) LIMIT 1", (change.fields.get('run_uid'),)).fetchone():
        return True
    if change.fields.get('kind') == 'worker_result' and _has_seal(change.fields.get('payload')):
        return True
    old = conn.execute('SELECT kind,payload,run_id FROM task_events WHERE uid=?', (change.uid,)).fetchone()
    if old and old[0] in ('worker_bound', 'owner_admitted') and conn.execute(
            "SELECT 1 FROM task_events WHERE run_id=? AND (kind='usage_run_sealed' OR "
            "(kind='worker_result' AND json_valid(payload) AND json_type(payload,'$.usage_seal')='object')) LIMIT 1", (old[2],)).fetchone():
        return True
    return bool(old and (old[0] in KINDS_V2 or (old[0] == 'worker_result' and _has_seal(old[1]))))


def _existing(conn, change, value):
    old = conn.execute('''SELECT e.task_id,r.uid,e.kind,e.payload,e.origin_gateway FROM task_events e
        LEFT JOIN task_runs r ON r.id=e.run_id WHERE e.uid=?''', (change.uid,)).fetchone()
    if old is None:
        return None
    try:
        expected = _identity(change.fields.get('task_id'), change.fields.get('run_uid'), change.fields.get('kind'), value, change.origin_gateway)
        return 'duplicate' if _identity(*old) == expected else 'conflict'
    except (ValueError, TypeError, RecursionError):
        return 'conflict'


def _seal_check(conn, change, seal, value, run):
    task, owner = change.fields['task_id'], change.origin_gateway
    if seal['task_id'] != task or seal['run_uid'] != change.fields['run_uid'] or seal['owner_gateway'] != owner:
        return 'invalid'
    if dict(status=run[1], started_at=run[2], ended_at=run[3]) != seal['closure']:
        return 'conflict'
    expected = {uid: (KINDS[v['action']], v) for uid, v in seal['records']}
    expected.update({v['event_uid']: ('usage_worker_reserved', {k: x for k, x in v.items() if k != 'event_uid'}) for v in seal['reservations']})
    expected.update({v['uid']: (v['kind'], v['payload']) for v in seal['bindings']})
    bound = False
    for uid, kind, raw, origin in conn.execute('SELECT uid,kind,payload,origin_gateway FROM task_events WHERE task_id=? AND run_id=?', (task, run[0])):
        if kind not in (*KINDS_V2, 'owner_admitted', 'worker_bound', 'worker_result'):
            continue
        detail = _payload(raw)
        if kind in (*KINDS_V2, 'owner_admitted', 'worker_bound'):
            if kind == 'usage_run_sealed':
                if detail != seal or origin != owner:
                    return 'conflict'
            elif expected.get(uid) != (kind, detail) or origin != owner:
                return 'conflict'
            if kind == 'worker_bound' and detail.get('claim_lock') == seal['claim_lock']:
                bound = True
        elif kind == 'worker_result':
            if 'usage_seal' in detail:
                if detail['usage_seal'] != seal or origin != owner:
                    return 'conflict'
            elif origin != owner or not _known_usage(detail.get('usage', {})) or any(
                    v > seal['usage'].get(k, -1) for k, v in detail.get('usage', {}).items()):
                return 'conflict'
    if not bound:
        return 'dependency'
    if change.fields['kind'] == 'worker_result':
        bindings = [v['payload'] for v in seal['bindings'] if v['kind'] == 'worker_bound']
        if (run[1] != 'done' or value.get('usage_final') is not seal['exact']
                or type(value.get('exit_code')) is not int or value['exit_code'] != 0 or value.get('continuable')
                or value.get('usage') != seal['usage'] or value.get('claim_lock') != seal['claim_lock']
                or not bindings or value.get('pid') != bindings[-1].get('pid')):
            return 'invalid'
    return None


def classify(conn, change, *, check_existing=True):
    """Return typed refusal or local run FK; pending_sync never supplies custody."""
    try:
        value = _payload(change.fields.get('payload'))
        old = _existing(conn, change, value) if check_existing else None
        if old:
            return old, None
        if not change.origin_gateway or not change.uid or change.op != 'upsert':
            return 'invalid', None
        task, run_uid = change.fields['task_id'], change.fields['run_uid']
        if not task or not run_uid:
            return 'invalid', None
        run = conn.execute('SELECT id,status,started_at,ended_at FROM task_runs WHERE task_id=? AND uid=?', (task, run_uid)).fetchone()
        if run is None or run[1] == 'pending_sync':
            return 'dependency', None
        kind = change.fields['kind']
        if kind == 'worker_result' and 'usage_seal' not in value:
            return _partial_check(conn, change, value, run[0]), run[0]
        seal = validate(value['usage_seal'] if kind == 'worker_result' else value) if kind in ('worker_result', 'usage_run_sealed') else None
        if seal is not None:
            if run[3] is None:
                return 'dependency', None
            reason = _seal_check(conn, change, seal, value, run)
        else:
            reason = _detail_check(conn, change, value, run[0])
        return reason, run[0]
    except (ValueError, TypeError, KeyError, IndexError, RecursionError, RuntimeStoreError):
        return 'invalid', None


def _known_usage(usage):
    from hermes_cli.kanban_usage_accounting import valid_counter
    from hermes_cli.kanban_usage_journal import COUNTERS
    if not isinstance(usage, dict) or set(usage) - {*COUNTERS, 'cost_usd'}:
        return False
    return all((finite_number(v) and v >= 0) if k == 'cost_usd'
               else valid_counter(v) for k, v in usage.items())


def _partial_check(conn, change, value, rid):
    if value.get('usage_final') is not False or value.get('usage_no_turn') is not False:
        return 'invalid'
    usage = value.get('usage', {})
    if not _known_usage(usage):
        return 'invalid'
    bounds = conn.execute("SELECT payload,origin_gateway FROM task_events WHERE task_id=? AND run_id=? AND kind='worker_bound'",
                          (change.fields['task_id'], rid)).fetchall()
    if not any(origin == change.origin_gateway and _payload(raw).get('claim_lock') == value.get('claim_lock')
               and _payload(raw).get('pid') == value.get('pid') for raw, origin in bounds):
        return 'dependency'
    for raw, kind, origin in conn.execute("SELECT payload,kind,origin_gateway FROM task_events WHERE task_id=? AND run_id=? AND kind IN ('usage_run_sealed','worker_result')", (change.fields['task_id'], rid)):
        carrier = _payload(raw)
        if kind == 'worker_result' and 'usage_seal' not in carrier:
            continue
        seal = validate(carrier['usage_seal'] if kind == 'worker_result' else carrier)
        if origin != change.origin_gateway or any(v > seal['usage'].get(k, -1) for k, v in usage.items()):
            return 'conflict'
    return None


def _detail_check(conn, change, value, rid):
    if change.fields['kind'] in KINDS_V2:
        from hermes_cli.kanban_usage_journal import validate_execution
        validate_execution(value['execution'])
        if (type(value['version']) is not int or value['version'] != 2 or value['run_uid'] != change.fields['run_uid']
                or not value.get('claim_lock') or value.get('record_digest') != digest({k: v for k, v in value.items() if k != 'record_digest'})):
            return 'invalid'
        binds = conn.execute("SELECT payload,origin_gateway FROM task_events WHERE task_id=? AND run_id=? AND kind='worker_bound'",
                             (change.fields['task_id'], rid)).fetchall()
        if not any(origin == change.origin_gateway and _payload(raw).get('claim_lock') == value['claim_lock'] for raw, origin in binds):
            return 'dependency'
    # Every already accepted full carrier constrains subsequent details, even
    # if that detail has a different immutable UID. Never overwrite the root.
    for raw, kind, origin in conn.execute("SELECT payload,kind,origin_gateway FROM task_events WHERE task_id=? AND run_id=? AND kind IN ('usage_run_sealed','worker_result')", (change.fields['task_id'], rid)):
        carrier = _payload(raw)
        if kind == 'worker_result' and 'usage_seal' not in carrier:
            continue
        seal = validate(carrier['usage_seal'] if kind == 'worker_result' else carrier)
        if origin != change.origin_gateway:
            return 'conflict'
        expected = {uid: (KINDS[v['action']], v) for uid, v in seal['records']}
        expected.update({r['event_uid']: ('usage_worker_reserved', {k: v for k, v in r.items() if k != 'event_uid'}) for r in seal['reservations']})
        expected.update({r['uid']: (r['kind'], r['payload']) for r in seal['bindings']})
        if expected.get(change.uid) != (change.fields['kind'], value):
            return 'conflict'
    return None


def retain(conn, change, reason):
    wire = encoded(asdict(change))
    old = conn.execute('SELECT e.task_id,r.uid FROM task_events e LEFT JOIN task_runs r ON r.id=e.run_id WHERE e.uid=?', (change.uid,)).fetchone()
    task = old[0] if old else change.fields.get('task_id') or ''
    run_uid = old[1] if old else change.fields.get('run_uid')
    key = change.origin_gateway, change.uid, digest(asdict(change))
    prior = conn.execute('SELECT wire,task_id,run_uid FROM usage_sync_retained WHERE origin=? AND event_uid=? AND wire_digest=?', key).fetchone()
    if prior is not None:
        if tuple(prior) != (wire, task, run_uid):
            raise RuntimeStoreError('usage_retention_identity_conflict')
        if reason != 'dependency':
            from hermes_cli.kanban_usage_ingress_schema import diagnose
            diagnose(conn, key, reason, int(time.time()))
        return  # first observation and its timestamp are immutable
    conn.execute('''INSERT OR IGNORE INTO usage_sync_retained
        (origin,event_uid,wire_digest,task_id,run_uid,wire,reason,observed_at) VALUES(?,?,?,?,?,?,?,?)''',
        (change.origin_gateway, change.uid, digest(asdict(change)), task, run_uid, wire, reason, int(time.time())))


@contextmanager
def projection(conn, change):
    """At most ONE exact row on ONE writer; every refusal is durably retained."""
    if not _candidate(conn, change):
        yield True
        return
    if _CONTEXT.get() is not None or not conn.in_transaction:
        raise RuntimeStoreError('usage_ingress_context_invalid')
    reason, rid = classify(conn, change)
    if reason is not None:
        if reason != 'duplicate':
            retain(conn, change, reason)
        yield False
        return
    f = change.fields
    # _local_fields preserves task-event payload bytes; origin comes ONLY from
    # RemoteChange's authenticated transport envelope, never fields/payload.
    row = (change.uid, f['task_id'], rid, f['kind'], f['payload'], change.origin_gateway)
    token = _CONTEXT.set((conn, row))
    try:
        yield True
    finally:
        _CONTEXT.reset(token)


def replay(conn, apply_one, own, result):
    """Writer-bound dependency retries; originals and replay markers commit together."""
    from hermes_cli.kanban_db_sync import RemoteChange
    from hermes_cli.kanban_usage_ingress_schema import unresolved
    rows = [row for row in unresolved(conn) if row[4] == 'dependency']
    for origin, uid, wire_digest, wire, _ in rows:
        change = RemoteChange(**json.loads(wire))
        reason, _ = classify(conn, change)
        if reason in ('dependency',):
            continue
        if reason is not None and reason != 'duplicate':
            # Keep the first observation and append a restrictive diagnosis.
            retain(conn, change, reason)
            continue
        if reason != 'duplicate':
            from hermes_cli.kanban_containment_replica import projection as containment_projection
            with containment_projection(conn, change):
                apply_one(conn, change, own, result)
        # A frozen/held row skipped by an independent guard is not a replay.
        if _existing(conn, change, _payload(change.fields['payload'])) != 'duplicate':
            continue
        conn.execute('''INSERT OR IGNORE INTO usage_sync_replayed
            (origin,event_uid,wire_digest,applied_uid,applied_digest,replayed_at) VALUES(?,?,?,?,?,?)''',
            (origin, uid, wire_digest, uid, digest(change.fields), int(time.time())))
