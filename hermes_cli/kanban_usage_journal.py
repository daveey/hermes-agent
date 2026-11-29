"""Owner-issued request journal in the ordinary board event stream. [daveey]

Private writer primitive. binding/execution are owner-resolved, never wire fields.
The caller must commit this board transaction BEFORE acknowledging runtime persist.
This module alone does not enable v2 production or authorize a legacy true final.
"""
from __future__ import annotations

import json
import math

from hermes_cli.kanban_selfwork_local_source import digest
from hermes_state_runtime import RuntimeStoreError

COUNTERS = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens')
KINDS = dict(begin_execution='usage_execution_started', begin_request='usage_request_started',
             observe_request='usage_request_observed', close_execution='usage_execution_closed')
_FIELDS = dict(begin_execution=set(), begin_request={'adapter', 'logical_id', 'coverage'},
               observe_request={'request_ordinal', 'usage', 'terminal', 'complete'}, close_execution=set())


def _refuse(reason):
    raise RuntimeStoreError(reason)


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 2048


def finite_number(value):
    """JSON integers may overflow the float conversion used by math.isfinite."""
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _payload(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get('action'), str) or payload['action'] not in _FIELDS:
        _refuse('invalid_params')
    action = payload['action']
    if set(payload) != _FIELDS[action] | {'action'}:
        _refuse('invalid_params')
    if action == 'begin_request':
        if (not _text(payload['adapter']) or payload['logical_id'] is not None and not _text(payload['logical_id'])
                or payload['coverage'] not in ('single_attempt', 'opaque')):
            _refuse('invalid_params')
    if action == 'observe_request':
        usage = payload['usage']
        if (type(payload['request_ordinal']) is not int or payload['request_ordinal'] < 1
                or type(payload['terminal']) is not bool or type(payload['complete']) is not bool
                or not isinstance(usage, dict) or set(usage) - {*COUNTERS, 'cost_usd'}):
            _refuse('invalid_params')
        for key, value in usage.items():
            valid = (finite_number(value) and value >= 0) if key == 'cost_usd' else (type(value) is int and value >= 0)
            if not valid:
                _refuse('invalid_params')
        if payload['complete'] and (not payload['terminal'] or not set(COUNTERS) <= set(usage)):
            _refuse('usage_observation_incomplete')
    return action


def _origin(conn):
    from hermes_cli.kanban_db_sync import sync_state
    return str((sync_state(conn) or {}).get('gateway_id') or 'local')


def records(conn, task, run_id, run_uid):
    """Read exact committed/staged source inventory, refusing ambiguity, not summing snapshots."""
    result, keys = [], set()
    origin = _origin(conn)
    rows = conn.execute('SELECT uid,kind,payload,origin_gateway FROM task_events WHERE task_id=? AND run_id=? '
                        'AND kind IN (?,?,?,?) ORDER BY id', (task, run_id, *KINDS.values()))
    for uid, kind, raw, source in rows:
        try:
            value = json.loads(raw)
            key = (value['execution_id'], value['generation'], value['sequence'], value['action'])
            canonical = digest({k: v for k, v in value.items() if k != 'record_digest'})
            if (value['version'] != 2 or value['run_uid'] != run_uid or kind != KINDS[value['action']]
                    or canonical != value['record_digest'] or (source or origin) != origin or key in keys):
                _refuse('usage_inventory_conflict')
        except (KeyError, TypeError, ValueError):
            _refuse('usage_inventory_invalid')
        keys.add(key)
        result.append((uid, value))
    return result


def validate_execution(execution):
    if (not isinstance(execution, dict) or set(execution) != {'execution_id', 'generation', 'session_id', 'pid', 'birth'}
            or not _text(execution['execution_id']) or not _text(execution['session_id'])
            or type(execution['generation']) is not int or execution['generation'] < 0
            or type(execution['pid']) is not int or execution['pid'] < 1
            or not finite_number(execution['birth'])):
        _refuse('invalid_params')


def _scope(conn, binding, execution):
    validate_execution(execution)
    row = conn.execute('SELECT uid,task_id,status,claim_lock,ended_at FROM task_runs WHERE id=?', (binding['run_id'],)).fetchone()
    if row is None or not row[0] or row[1] != binding['task_id'] or row[3] != binding['claim_lock']:
        _refuse('stale_kanban_claim')
    return row


def _current(conn, binding, execution, run, *, action):
    task = conn.execute('SELECT status,current_run_id,claim_lock FROM tasks WHERE id=?', (binding['task_id'],)).fetchone()
    live = (task is not None and tuple(task) == ('running', binding['run_id'], binding['claim_lock'])
            and run[2] == 'running' and run[4] is None)
    # Lifecycle tools finish the product before the model's final reply. The
    # SAME adopted execution may finish that response, but no new execution can
    # start on a closed run. Reclaim/release never authorizes another callback.
    finishing = action != 'begin_execution' and run[2] == 'done' and run[4] is not None
    if not live and not finishing and action != 'close_execution':
        _refuse('stale_kanban_claim')
    admitted = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='owner_admitted' ORDER BY id DESC LIMIT 1",
                            (binding['task_id'], binding['run_id'])).fetchone()
    if admitted is None or json.loads(admitted[0]).get('session_id') != binding.get('accounting_session_id', execution['session_id']):
        _refuse('usage_owner_binding_unavailable')
    if conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='usage_run_sealed'",
                    (binding['task_id'], binding['run_id'])).fetchone():
        _refuse('usage_run_sealed')


def _requests(inventory):
    requests = []
    for _, value in inventory:
        if value['action'] == 'begin_request':
            if value['request_ordinal'] != len(requests) + 1:
                _refuse('usage_request_inventory_invalid')
            requests.append(dict(start=value, observation=None))
        elif value['action'] == 'observe_request':
            ordinal = value['payload']['request_ordinal']
            if not 1 <= ordinal <= len(requests) or requests[ordinal-1]['observation'] is not None:
                _refuse('usage_request_inventory_invalid')
            requests[ordinal-1]['observation'] = value
    return requests


def _effect(inventory, own, action, payload, execution):
    starts = [v for _, v in inventory if v['action'] == 'begin_execution']
    if action == 'begin_execution':
        if own:
            _refuse('usage_execution_conflict')
        # Existing start-chain is validated before extending it; the owner never
        # reconstructs a fresh empty inventory after a process restart.
        predecessor = None
        for index, value in enumerate(starts, 1):
            if value['execution_index'] != index or value['predecessor'] != predecessor:
                _refuse('usage_execution_inventory_invalid')
            predecessor = value['record_digest']
        return dict(execution_index=len(starts)+1, predecessor=predecessor)
    if not own or own[0][1]['action'] != 'begin_execution':
        _refuse('usage_execution_missing')
    if any(v['action'] == 'close_execution' for _, v in own):
        _refuse('usage_execution_closed')
    if any(v['execution'] != execution for _, v in own):
        _refuse('usage_execution_conflict')
    requests = _requests(own)
    if action == 'begin_request':
        return dict(request_ordinal=len(requests)+1)
    if action == 'observe_request':
        ordinal = payload['request_ordinal']
        if ordinal > len(requests) or requests[ordinal-1]['observation'] is not None:
            _refuse('usage_request_unavailable')
        if payload['complete'] and requests[ordinal-1]['start']['payload']['coverage'] != 'single_attempt':
            _refuse('usage_opaque_request')
        return {}
    usage, exact = {}, True
    for request in requests:
        observation = request['observation']
        exact = exact and observation is not None and observation['payload']['complete']
        for key, value in (observation['payload']['usage'] if observation else {}).items():
            usage[key] = usage.get(key, 0) + value
    if not requests:
        usage = dict.fromkeys(COUNTERS, 0)  # explicit owner-observed empty request set
    return dict(request_count=len(requests), requests=requests, requests_digest=digest(requests), usage=usage, exact=exact)


def apply(conn, *, binding, execution, sequence, payload):
    """Append once under caller's board writer; return only AFTER caller commits.

    Same persistence sequence/action with different bytes always refuses. An exact
    already-committed replay may be recovered after closure, but caller still must
    authenticate the original execution's runtime receipt before ACK.
    """
    if not conn.in_transaction:
        _refuse('usage_writer_required')
    action = _payload(payload)
    if type(sequence) is not int or sequence < 1:
        _refuse('invalid_params')
    run = _scope(conn, binding, execution)
    inventory = records(conn, binding['task_id'], binding['run_id'], run[0])
    own = [(uid, v) for uid, v in inventory if v['execution_id'] == execution['execution_id'] and v['generation'] == execution['generation']]
    for uid, old in own:
        if old['sequence'] == sequence:
            if old['action'] != action or old['payload'] != payload or old['execution'] != execution:
                _refuse('usage_operation_conflict')
            return dict(old['result'], event_uid=uid)
    if own and sequence <= max(v['sequence'] for _, v in own):
        _refuse('usage_sequence_invalid')
    _current(conn, binding, execution, run, action=action)
    effect = _effect(inventory, own, action, payload, execution)
    result = dict(protocol=2, run_uid=run[0], **{k: effect[k] for k in ('execution_index', 'request_ordinal', 'request_count', 'usage', 'exact') if k in effect})
    value = dict(version=2, run_uid=run[0], claim_lock=binding['claim_lock'], execution=execution,
                 execution_id=execution['execution_id'], generation=execution['generation'], sequence=sequence,
                 action=action, payload=payload, result=result, **effect)
    value['record_digest'] = digest(value)
    from hermes_cli import kanban_db as kb
    kb._append_event(conn, binding['task_id'], KINDS[action], value, run_id=binding['run_id'])
    uid = conn.execute('SELECT uid FROM task_events WHERE task_id=? AND run_id=? AND kind=? ORDER BY id DESC LIMIT 1',
                       (binding['task_id'], binding['run_id'], KINDS[action])).fetchone()[0]
    if not _text(uid):
        _refuse('usage_journal_identity_unavailable')
    return dict(result, event_uid=uid)
