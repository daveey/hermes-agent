"""Authenticated owner operation for board-before-runtime usage receipts. [daveey]

No task/run/board/path selector on the worker wire. The admitted native policy
supplies binding; worker claim/epoch/sequence are the existing runtime fences.
"""
from functools import partial
from pathlib import Path
import json

from hermes_state_runtime import RuntimeStoreError, apply_worker_receipt


def _board_first(db, runtime_conn, session_id, payload, *, binding, execution, sequence):
    # apply_worker_receipt has verified current epoch/assignment/sequence while
    # holding its runtime writer. This call performs no RPC or network operation.
    # A board COMMIT followed by failed runtime receipt is intentional: exact-key
    # retry reads the same board result, never allocates a second request ordinal.
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_usage_journal import apply
    with connect_closing(Path(binding['db'])) as conn, kb.write_txn(conn):
        result = apply(conn, binding=binding, execution=execution, sequence=sequence, payload=payload)
        if payload.get('action') == 'close_execution':
            from hermes_cli.kanban_usage_result import finish_result
            finish_result(conn, binding)
    return result


def persist_usage(db, params, binding):
    """Private post-auth operation; runtime guards run BEFORE the first board effect."""
    execution = {key: params[key] for key in ('execution_id', 'generation', 'session_id', 'pid', 'birth')}
    from hermes_state_worker_compression import worker_claim_origin
    execution['session_id'] = worker_claim_origin(db, params)
    handler = partial(_board_first, binding=binding, execution=execution, sequence=params['sequence'])
    return apply_worker_receipt(db, **{key: params[key] for key in (
        'epoch', 'execution_id', 'session_id', 'generation', 'sequence', 'operation', 'payload')},
        handlers={'kanban.usage': handler})


def _binding(authority, session_id, execution_id=None):
    from gateway.session_policy import policy_for_source
    from hermes_state_runtime_workers import CHILD_SEPARATOR
    if execution_id and CHILD_SEPARATOR in execution_id:
        root = execution_id.split(CHILD_SEPARATOR, 1)[0]
        with authority.db._read_ctx() as conn:
            row = conn.execute('SELECT session_id FROM worker_executions WHERE execution_id=?', (root,)).fetchone()
        if row is None:
            raise RuntimeStoreError('usage_admitted_policy_required')
        session_id = row[0]
    logical = authority.logical_owner(session_id)
    live = authority.sessions.get(logical)
    policy = policy_for_source(authority.runner, live.source) if live is not None else None
    if policy is None or policy.source != 'kanban' or not policy.kanban_json:
        # Only trusted runtime ancestry above selects a delegated root. Physical
        # compression is already resolved by the owner's durable lineage; it
        # must not change the admitted policy or the accounting session identity.
        raise RuntimeStoreError('usage_admitted_policy_required')
    context = json.loads(policy.kanban_json)
    if not isinstance(context, dict) or not {'db', 'task_id', 'run_id', 'claim_lock'} <= set(context):
        raise RuntimeStoreError('usage_admitted_policy_required')
    return dict(context, accounting_session_id=logical)


def optional_binding(authority, params):
    """Only trusted runtime ancestry can connect a reserved child to a root run."""
    from gateway.session_policy import policy_for_source
    from hermes_state_runtime_workers import CHILD_SEPARATOR
    root = params['execution_id'].split(CHILD_SEPARATOR, 1)[0]
    with authority.db._read_ctx() as conn:
        row = conn.execute('SELECT session_id FROM worker_executions WHERE execution_id=?', (root,)).fetchone()
    session_id = row[0] if row else params['session_id']
    sessions = getattr(authority, 'sessions', {})
    if not sessions:
        return None
    live = sessions.get(authority.logical_owner(session_id))
    policy = policy_for_source(authority.runner, live.source) if live is not None else None
    if policy is None or policy.source != 'kanban' or not policy.kanban_json:
        return None
    return _binding(authority, params['session_id'], params['execution_id'])


def reserve_adopted(authority, params):
    """Durable source inventory before an adopted worker can hydrate credentials.

    Generic sessions remain unchanged. An unsynced legacy board cannot mint v2
    identities and remains uncertifiable; production v2 bootstrap is not enabled.
    """
    binding = optional_binding(authority, params)
    if binding is None:
        return
    execution = {key: params[key] for key in ('execution_id', 'generation', 'session_id', 'pid', 'birth')}
    reserve_child_usage(binding, execution, authority.epoch)


def bootstrap_protocol(policy, scope):
    """Only a committed exact reservation can opt a bootstrap into v2."""
    if not policy.kanban_json:
        return {}
    binding = json.loads(policy.kanban_json)
    if binding.get('usage_protocol') is None:
        return {}
    if type(binding['usage_protocol']) is not int or binding['usage_protocol'] != 2:
        raise RuntimeStoreError('usage_protocol_required')
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.kanban_usage_inventory import reservations
    with connect_closing(Path(binding['db'])) as conn:
        row = conn.execute('SELECT uid FROM task_runs WHERE task_id=? AND id=?',
                           (binding['task_id'], binding['run_id'])).fetchone()
        values = reservations(conn, binding['task_id'], binding['run_id'], row[0] if row else None)
    value = values.get((scope['execution_id'], scope['generation']))
    execution = {k: scope[k] for k in ('execution_id', 'generation', 'session_id', 'pid', 'birth')}
    if (not value or value.get('required_protocol') != 2 or value['execution'] != execution
            or value['claim_lock'] != binding['claim_lock'] or value['owner_epoch'] != scope['epoch']):
        raise RuntimeStoreError('usage_required_reservation_missing')
    return {'usage_protocol': 2}


def reserve_required_root(authority, scope):
    """Trusted frozen native policy, not presence of generic legacy reservations."""
    binding = optional_binding(authority, scope)
    if binding is not None and binding.get('usage_protocol') is not None:
        if type(binding['usage_protocol']) is not int or binding['usage_protocol'] != 2:
            raise RuntimeStoreError('usage_protocol_required')
        reserve_child_usage(binding, scope, authority.epoch)


def reserve_child_usage(binding, scope, epoch):
    execution = {key: scope[key] for key in ('execution_id', 'generation', 'session_id', 'pid', 'birth')}
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_usage_inventory import reserve
    with connect_closing(Path(binding['db'])) as conn, kb.write_txn(conn):
        if 'uid' not in {r[1] for r in conn.execute('PRAGMA table_info(task_runs)')}:
            if binding.get('usage_protocol') is not None:
                raise RuntimeStoreError('usage_run_uid_required')
            return
        reserve(conn, binding, execution, epoch)


async def worker_usage_request(connection, ref, params):
    import asyncio
    from gateway.session_worker import _SCOPE, _claim, _verify
    if set(params) != _SCOPE | {'epoch', 'sequence', 'operation', 'payload'}:
        raise RuntimeStoreError('invalid_params')
    claim = _claim(connection, ref, params)
    if 'worker:adopt' not in connection.actor.capabilities:
        raise RuntimeStoreError('permission_denied')
    _verify(connection, ref, params, claim)
    binding = _binding(connection.authority, params['session_id'], params['execution_id'])
    return await asyncio.to_thread(persist_usage, connection.authority.db, params, binding)
