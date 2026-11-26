"""Source adoption/reservation and same-root child accounting via actual worker RPC. [daveey]"""
import json

import pytest

from gateway.session_contract import SessionRef
from gateway.session_worker import worker_request
from hermes_cli.kanban_db_connect import connect_closing
from tests.gateway import test_worker_usage_auth as auth

running = auth.running
live_claim = auth.live_claim


@pytest.mark.asyncio
async def test_adopt_records_inventory_before_reply_and_child_reservation_is_same_root(live_claim):
    connection, ref, params, board = live_claim
    scope = {k: v for k, v in params.items() if k not in ('epoch', 'sequence', 'operation', 'payload')}
    await worker_request(connection, ref, scope, operation='adopt')
    await worker_request(connection, ref, scope, operation='adopt')
    with connect_closing(board[0]) as conn:
        reserved = conn.execute("SELECT payload FROM task_events WHERE kind='usage_worker_reserved'").fetchall()
    assert len(reserved) == 1
    assert json.loads(reserved[0][0])['execution']['pid'] == params['pid']
    await worker_request(connection, ref, params, operation='persist')
    child_secret = 'fixture-child-secret-1234'
    child = await worker_request(connection, ref, dict(params, sequence=2, operation='child.reserve',
                                  payload={'secret': child_secret}), operation='persist')
    child_scope = dict(params, **child['child'], sequence=1, secret=child_secret)
    child_ref = SessionRef(ref.profile_id, child_scope['session_id'])
    begin = await worker_request(connection, child_ref, child_scope, operation='persist')
    assert begin['protocol'] == 2 and begin['run_uid']
    assert begin['execution_index'] == 2
    await worker_request(connection, child_ref, dict(child_scope, sequence=2, payload={'action': 'close_execution'}), operation='persist')
    with connect_closing(board[0]) as conn:
        reservations = [json.loads(r[0]) for r in conn.execute("SELECT payload FROM task_events WHERE kind='usage_worker_reserved'")]
        starts = [json.loads(r[0]) for r in conn.execute("SELECT payload FROM task_events WHERE kind='usage_execution_started'")]
    assert len(reservations) == len(starts) == 2
    assert {r['run_uid'] for r in reservations} == {begin['run_uid']}
    assert {r['execution']['session_id'] for r in reservations} == {params['session_id'], child_scope['session_id']}
