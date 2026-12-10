"""Room work behavior contracts."""

import json
from gateway import hosted_room_driver as driver
from gateway import hosted_room_work_records as work
from persistence.gateway.hosted_rooms import HostedTaskIdentity, RemoteRunReceipt
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
import asyncio
from types import SimpleNamespace
import pytest
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


# A real peer receipt insertion immediately updates passive evidence.
def test_remote_receipt_is_captured_without_another_driver_transition(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.hosted_rooms.create_room(placement='profile', room_id='room', name='Room', members=[{'profile':'ops','handle':'ops', 'target': {'kind':'peer','installation_id':'peer','profile':'ops'}}], authority_gateway_id='owner')
        store.hosted_rooms.append_event(placement='profile', room_id='room', event_id='input', kind='message.user',
            actor={'kind':'user','id':'alice'}, payload={'text':'hello'}, authority_gateway_id='owner', authority_epoch=1)
        driver.admit_task(store, HostedTaskIdentity('room','task','thread','turn'), placement='profile',
            payload={'target_profile':'ops','prompt':'hello','source_event_seq':1}, clock=lambda: 10)
        record = dict(room_id='room', home_install_id='owner', authority_gateway_id='owner',
            authority_epoch=1, member_id='ops', target_install_id='peer', target_profile='ops',
            task_id='task', execution_generation=1, run_id='run', session_id='session')
        store.hosted_room_peers.upsert_remote_run_receipt(placement='profile', receipt=RemoteRunReceipt(**record))
        with raw_holder(store)._read_ctx() as conn:
            evidence = json.loads(conn.execute(f"SELECT record_json FROM {work.SOURCE_TABLE} WHERE disposition='current' ORDER BY revision DESC LIMIT 1").fetchone()[0])
    assert evidence['receipts'] == [record], json.dumps(evidence)


# Canonical hosted producer reaches passive capture without an explicit publisher.
@pytest.mark.asyncio
async def test_canonical_send_and_stop_retain_driver_evidence(tmp_path, monkeypatch):
    from gateway.session_hosted_service import CanonicalHostedRoomService
    from gateway import hosted_room_work_records as work
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    with storage_handle(tmp_path) as db:
        authority = SimpleNamespace(db=db, persistence=storage_handle(tmp_path), profile_id=str(tmp_path),
                                    epoch=db.runtime.begin_epoch(instance_id='test'))
        service = CanonicalHostedRoomService(authority, asyncio.get_running_loop())
        service.create_room(room_id='room', name='Room', owner='alice', members=[
            {'member_id': 'one', 'profile': 'default', 'handle': 'one'},
            {'member_id': 'two', 'profile': 'other', 'handle': 'two',
             'target': {'kind': 'peer', 'installation_id': 'peer', 'profile': 'other',
                        'peer_id': 'peer', 'capability_digest': 'a' * 64}}])
        service.send(room_id='room', event_id='input', payload={'text': '@one hello', 'thread_id': 'thread'})
        def evidence():
            with raw_holder(db)._read_ctx() as conn:
                row = conn.execute(f'SELECT record_json FROM {work.SOURCE_TABLE}').fetchone()
                assert row is not None
                return work.validate(json.loads(row[0]))
        before = evidence()
        assert before['availability'] == 'available'
        assert before['tasks'][0]['phase'] == 'queued'
        service.stop_room('room', cancel_id='stop')
        after = evidence()
        assert after['revision'] > before['revision']
        assert after['tasks'][0]['phase'] == 'cancelled'
        assert after['stop']['cancel_id'] == 'stop'
        assert after['stop']['revocation_complete'] is False
