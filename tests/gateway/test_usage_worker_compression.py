"""Accounting stays bound to its admitted execution across physical compression."""
import json
from dataclasses import replace

import pytest

from gateway.session_contract import SessionRef
from gateway.session_worker import worker_request
from hermes_cli.kanban_db_connect import connect_closing
from tests.gateway import test_worker_usage_auth as auth

running = auth.running
live_claim = auth.live_claim


@pytest.mark.asyncio
async def test_usage_after_real_worker_compression_keeps_original_execution(live_claim):
    connection, ref, params, board = live_claim
    owner = connection.authority
    root = params['session_id']
    live = owner.sessions[root]
    adapter = owner.runner._adapter_for_source(live.source)
    policy = adapter.policies[live.source.chat_id]
    adapter.policies[live.source.chat_id] = replace(policy,
        kanban_json=json.dumps(dict(board[1], usage_protocol=2)))
    scope = {k: v for k, v in params.items() if k not in ('epoch', 'sequence', 'operation', 'payload')}
    await worker_request(connection, ref, scope, operation='adopt')
    await worker_request(connection, ref, params, operation='persist')
    holder = 'usage-compression-holder'
    assert owner.db.try_acquire_compression_lock(root, holder)
    child = root + '-compressed'
    publication = await worker_request(connection, ref, dict(params, sequence=2,
        operation='compression.publish', payload={
            'child_session_id': child, 'source': 'kanban',
            'messages': [{'role': 'assistant', 'content': 'summary'}],
            'model': None, 'model_config': None, 'system_prompt': None,
            'cwd': None, 'profile_name': None, 'compression_lock_holder': holder,
            'require_compression_lease': True, 'require_lease_refresh': False,
            'lease_ttl_seconds': 300.0, 'watermark': None, 'watermark_ceiling': None,
        }), operation='persist')
    assert publication['worker_assignment'] == {'parent': root, 'session_id': child}
    assert owner.logical_owner(child) == root
    moved = dict(params, session_id=child, sequence=3, payload={
        'action': 'begin_request', 'adapter': 'opaque', 'logical_id': None, 'coverage': 'opaque'})
    child_ref = SessionRef(ref.profile_id, child)
    answer = await worker_request(connection, child_ref, moved, operation='persist')
    assert answer['request_ordinal'] == 1
    assert await worker_request(connection, child_ref, moved, operation='persist') == answer
    close = await worker_request(connection, child_ref, dict(moved, sequence=4,
        payload={'action': 'close_execution'}), operation='persist')
    assert close['request_count'] == 1 and close['exact'] is False
    with connect_closing(board[0]) as conn:
        rows = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE kind IN ('usage_execution_started', 'usage_request_started', 'usage_execution_closed') ORDER BY id")]
    assert len(rows) == 3
    assert {r['execution']['session_id'] for r in rows} == {root}
    assert {r['execution']['execution_id'] for r in rows} == {params['execution_id']}
