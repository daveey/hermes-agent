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


def _binding(authority, session_id):
    from gateway.session_policy import policy_for_source
    logical = authority.logical_owner(session_id)
    live = authority.sessions.get(logical)
    policy = policy_for_source(authority.runner, live.source) if live is not None else None
    if policy is None or policy.source != 'kanban' or not policy.kanban_json or logical != session_id:
        # Same-run child coverage must be explicitly reserved by its owner. Do
        # not silently lend a root's policy to an unregistered child execution.
        raise RuntimeStoreError('usage_admitted_policy_required')
    context = json.loads(policy.kanban_json)
    if not isinstance(context, dict) or not {'db', 'task_id', 'run_id', 'claim_lock'} <= set(context):
        raise RuntimeStoreError('usage_admitted_policy_required')
    return context


async def worker_usage_request(connection, ref, params):
    import asyncio
    from gateway.session_worker import _SCOPE, _claim, _verify
    if set(params) != _SCOPE | {'epoch', 'sequence', 'operation', 'payload'}:
        raise RuntimeStoreError('invalid_params')
    claim = _claim(connection, ref, params)
    if 'worker:adopt' not in connection.actor.capabilities:
        raise RuntimeStoreError('permission_denied')
    _verify(connection, ref, params, claim)
    binding = _binding(connection.authority, params['session_id'])
    return await asyncio.to_thread(persist_usage, connection.authority.db, params, binding)
