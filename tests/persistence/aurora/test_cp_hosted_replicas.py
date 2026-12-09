"""Entire replica consumer contract through owned HTTP, with SQLite vetoed."""
from __future__ import annotations

import copy
import inspect
from types import SimpleNamespace

import pytest

from persistence.aurora.coordination_cp.hosted_replicas import CPHostedRoomReplicas
from persistence.aurora.coordination_cp.hosted_rooms import CPHostedRooms
from persistence.aurora.coordination_cp.hosted_peers import CPHostedRoomPeers
from persistence.gateway.hosted_rooms import HostedRoomReplicaRepository, ReplicaError
from tests._fixtures.persistence_sqlite.gateway.hosted_room_replicas import SQLiteHostedRoomReplicaRepository
from persistence.core.errors import PersistenceError
from tests.contracts.gateway import test_hosted_room_replicas_contract as contracts
from tests.persistence.aurora import test_cp_hosted_graph as graph

isolated_cp = graph.isolated_cp
cp = graph.cp
CONTRACTS = [(name, fn) for name, fn in vars(contracts).items() if name.startswith('test_')]


def store(cp):
    return SimpleNamespace(hosted_room_replicas=CPHostedRoomReplicas(cp.single, cp.shared_tx),
        hosted_rooms=CPHostedRooms(cp.graph, cp.shared_tx, cp.transfer),
        hosted_room_peers=CPHostedRoomPeers(cp.single, cp.shared_tx))


@pytest.mark.parametrize('name,case', CONTRACTS, ids=[name for name, _ in CONTRACTS])
def test_entire_existing_replica_contract(cp, name, case):
    backend = SimpleNamespace(open=lambda scope: store(cp))
    args = dict(backend=backend, scope_a='a', scope_b='b')
    case(**{k: args[k] for k in inspect.signature(case).parameters})


def test_every_public_replica_signature_preserved(cp):
    for contract in (HostedRoomReplicaRepository, SQLiteHostedRoomReplicaRepository):
        for name, fn in vars(contract).items():
            if name.startswith('_') or not callable(fn):
                continue
            actual = inspect.signature(getattr(CPHostedRoomReplicas, name))
            expected = inspect.signature(fn)
            assert list(actual.parameters) == list(expected.parameters)
            for key, param in expected.parameters.items():
                assert actual.parameters[key].kind == param.kind
                assert actual.parameters[key].default == param.default


@pytest.mark.parametrize('placement', ['profile', 'shared'])
@pytest.mark.parametrize('kind', ['readonly', 'closed', 'unready', 'unknown'])
def test_refusals_never_use_sqlite(cp, placement, kind):
    tx = cp.single if placement == 'profile' else cp.shared_tx
    if kind == 'readonly':
        tx.read_only = True
    elif kind == 'closed':
        tx.close()
    elif kind == 'unready':
        cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable'}}
    else:
        cp.replace_reply = 0, {}
    with pytest.raises(PersistenceError):
        store(cp).hosted_room_replicas.ingest_page(placement=placement, room_id='room', room_name='Room',
            members_json=contracts.MEMBERS_JSON, page=contracts._page(1), now=1)
    assert cp.reads == (1 if kind in ('unready', 'unknown') else 0)
    assert cp.replaces == (1 if kind == 'unknown' else 0)


@pytest.mark.parametrize('placement', ['profile', 'shared'])
def test_capacity_failure_after_first_row_does_not_publish_partial_events(cp, placement, monkeypatch):
    replica = store(cp).hosted_room_replicas
    from session_rules.hosted_rooms import _event_bytes
    monkeypatch.setattr('persistence.aurora.coordination_cp.hosted_replicas.MAX_REPLICA_EVENT_BYTES',
                        _event_bytes(contracts._event(1)) + 1)
    rows = cp.profile if placement == 'profile' else cp.shared
    before = copy.deepcopy(rows)
    with pytest.raises(ReplicaError, match='storage exhausted'):
        replica.ingest_page(placement=placement, room_id='room', room_name='Room', members_json='[]', page=contracts._page(1, 2, 3), now=1)
    assert rows == before and cp.replaces == 0


def test_promote_conflict_refreshes_source_without_duplicate_claim(cp):
    replicas = store(cp).hosted_room_replicas
    replicas.ingest_page(placement='shared', room_id='room', room_name='Room', members_json='[]', page=contracts._page(1), now=1)
    def compete(state, body):
        if state.replaces == 2:
            state.shared_revision += 1
            state.shared['hosted_room_replicas'][0].update(authority_epoch=3)
    cp.before_replace = compete
    result = replicas.promote_replica(placement='shared', room_id='room', local_gateway_id='new', now=2)
    assert result['authority_epoch'] == 4
    assert cp.replaces == 3 and cp.reads == 3
    assert len(cp.shared['hosted_room_events']) == 2
    assert cp.shared['hosted_room_replicas'] == cp.shared['hosted_room_replica_events'] == []


def test_unknown_promotion_commit_never_replayed(cp):
    replicas = store(cp).hosted_room_replicas
    replicas.ingest_page(placement='shared', room_id='room', room_name='Room', members_json='[]', page=contracts._page(1), now=1)
    cp.replace_reply = 0, {}
    with pytest.raises(PersistenceError):
        replicas.promote_replica(placement='shared', room_id='room', local_gateway_id='new', now=2)
    assert cp.replaces == cp.reads == 2
    assert len(cp.shared['hosted_rooms']) == 1 and len(cp.shared['hosted_room_events']) == 2
    assert cp.shared['hosted_room_replicas'] == cp.shared['hosted_room_replica_events'] == []

@pytest.mark.parametrize('placement', ['profile', 'shared'])
@pytest.mark.parametrize('status', ['pending', 'acked'])
def test_demote_freezes_former_authority_evidence_in_same_cas(cp, placement, status):
    from persistence.aurora.coordination_cp.hosted_work import capture, save
    from session_rules.hosted_rooms import PENDING_TABLE, SOURCE_TABLE

    repo = store(cp)
    repo.hosted_rooms.create_room(placement=placement, room_id='room', name='Room',
        members=[{'profile': 'default', 'member_id': 'member'}], authority_gateway_id='old', now=1)
    rows = cp.profile['hosted'] if placement == 'profile' else cp.shared
    record = capture(rows, room_id='room', local_gateway_id='old')
    save(rows, PENDING_TABLE, record, target_install_id='target', route_generation='route')
    rows[PENDING_TABLE][0]['status'] = status
    before = copy.deepcopy(rows)
    reads, writes = cp.reads, cp.replaces
    result = repo.hosted_room_replicas.demote_room(placement=placement, room_id='room',
        observed_gateway_id='new', observed_epoch=2, local_gateway_id='old', now=2)
    rows = cp.profile['hosted'] if placement == 'profile' else cp.shared
    assert result['authority_gateway_id'] == 'new' and result['authority_epoch'] == 2
    assert (cp.reads-reads, cp.replaces-writes) == (1, 1)
    for table, disposition in [(SOURCE_TABLE, 'historical'),
            (PENDING_TABLE, 'historical' if status == 'acked' else 'superseded_authority')]:
        expected = copy.deepcopy(before[table])
        expected[0]['disposition'] = disposition
        assert rows[table] == expected
    assert len(rows['hosted_room_events']) == len(before['hosted_room_events'])+1
    assert rows['hosted_rooms'][0]['revision'] == before['hosted_rooms'][0]['revision']+1
