"""Whole peer contract file through real CP public peer operations and HTTP.

Every original peer contract case uses the real CP room public repository too.
Separate SQLite-oracle cases compare retained capture/savepoint behavior.
"""
from __future__ import annotations

import copy
import dataclasses
import inspect
import json
import sqlite3
from types import SimpleNamespace

import pytest

from persistence.aurora.coordination_cp.hosted_peers import CPHostedRoomPeers
from persistence.aurora.coordination_cp import hosted_work
from persistence.aurora.coordination_cp.hosted_rooms import CPHostedRooms
from persistence.core.errors import PersistenceError
from persistence.gateway.hosted_rooms import AuthorityHistoryError, HostedRoomPeerRepository
from tests._fixtures.persistence_sqlite.gateway.hosted_room_peers import SQLiteHostedRoomPeerRepository
from tests.contracts.gateway import test_hosted_room_peers_contract as contracts
from tests.persistence.aurora import test_cp_hosted_graph as graph

isolated_cp = graph.isolated_cp
cp = graph.cp
_SQLITE_CONNECT = sqlite3.connect
CONTRACTS = [(name, fn) for name, fn in vars(contracts).items() if name.startswith('test_')]


def room_row(room_id='room', *, epoch=1, gateway='gw', members=None, now=5.0):
    return dict(room_id=room_id, name='Room', members_json=json.dumps([] if members is None else members),
                authority_gateway_id=gateway, authority_epoch=epoch, next_seq=1, event_bytes=0,
                revision=1, created_at=now, updated_at=now, disbanded_at=None)



@pytest.fixture
def peers(cp):
    return CPHostedRoomPeers(cp.single, cp.shared_tx)


@pytest.mark.parametrize('name,case', CONTRACTS, ids=[name for name, _ in CONTRACTS])
def test_complete_existing_peer_contract_file(cp, peers, name, case):
    store = SimpleNamespace(hosted_room_peers=peers, hosted_rooms=CPHostedRooms(cp.graph, cp.shared_tx, cp.transfer))
    backend = SimpleNamespace(open=lambda scope: store)
    arguments = dict(backend=backend, scope_a='a', scope_b='b')
    case(**{k: arguments[k] for k in inspect.signature(case).parameters})


def test_every_public_peer_operation_signature_preserved(peers):
    for contract in (SQLiteHostedRoomPeerRepository, HostedRoomPeerRepository):
        for name, fn in vars(contract).items():
            if name.startswith('_') or not callable(fn):
                continue
            actual = inspect.signature(getattr(type(peers), name))
            expected = inspect.signature(fn)
            assert list(actual.parameters) == list(expected.parameters), name
            for key, param in expected.parameters.items():
                assert actual.parameters[key].kind == param.kind, (name, key)
                assert actual.parameters[key].default == param.default, (name, key)


@pytest.mark.parametrize('placement', ['profile', 'shared'])
@pytest.mark.parametrize('kind', ['readonly', 'closed', 'unready', 'unknown'])
def test_public_peer_refusal_never_opens_sqlite(cp, peers, placement, kind):
    if kind == 'unready':
        cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable'}}
    elif kind == 'unknown':
        cp.replace_reply = 0, {}
    else:
        tx = cp.single if placement == 'profile' else cp.shared_tx
        if kind == 'readonly':
            tx.read_only = True
        else:
            tx.close()
    with pytest.raises(PersistenceError):
        peers.owe_room_grant_revoke(placement=placement, room_id='room', member_id='m', target_url='url',
                                   grant='g', expires_at=100, now=1)
    assert cp.reads == (1 if kind in ('unready', 'unknown') else 0)
    assert cp.replaces == (1 if kind == 'unknown' else 0)


@pytest.mark.parametrize('placement', ['profile', 'shared'])
def test_peer_probe_unprovisioned_raises_instead_of_legacy_empty(cp, peers, placement):
    cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable'}}
    with pytest.raises(PersistenceError):
        peers.probe_peer_room_reservation(placement=placement, room_id='room', target_profile='p1', now=1)
    assert cp.replaces == 0


@pytest.mark.parametrize('placement', ['profile', 'shared'])
def test_due_read_preserves_original_separate_prune_boundary_and_negative_limit(cp, peers, placement):
    for grant, expiry in [('a', 10), ('b', 100), ('c', 100)]:
        peers.owe_room_grant_revoke(placement=placement, room_id='room', member_id=grant, target_url='u',
                                   grant=grant, expires_at=expiry, now=1)
    before = cp.replaces
    assert [r['grant'] for r in peers.due_room_grant_revokes(placement=placement, limit=-1, now=20)] == ['b', 'c']
    assert cp.replaces == before+1
    assert peers.due_room_grant_revokes(placement=placement, limit=0, now=20) == []
    assert cp.replaces == before+1


def test_retirement_cap_failure_rolls_back_all_prior_owed_and_link_deletes(cp, peers, monkeypatch):
    monkeypatch.setattr('persistence.gateway.hosted_rooms.MAX_OWED_REVOKES', 1)
    for member in ('m1', 'm2'):
        peers.upsert_room_link_record(placement='profile', record=contracts._link(member_id=member), max_links=10)
    before, writes = copy.deepcopy(cp.profile), cp.replaces
    with pytest.raises(contracts.OwedRevokesFullError):
        peers.retire_room_link_records(placement='profile', room_id='room', owe_routes=True, now=1)
    assert cp.profile == before and cp.replaces == writes


def test_conflict_rechecks_reservation_ranking_against_competitor(cp, peers):
    def compete(state, body):
        if state.replaces == 1:
            state.profile['revisions']['hosted'] += 1
            state.profile['hosted']['hosted_room_peer_reservations'].append(dict(
                room_id='room', member_id='competitor', target_profile='p1', authority_gateway_id='new',
                authority_epoch=2, expires_at=100, revoked_at=None, created_at=1, updated_at=1))
    cp.before_replace = compete
    with pytest.raises(contracts.AuthorityConflictError):
        peers.reserve_peer_room(placement='profile', claims=contracts.CLAIMS, expires_at=100, now=1)
    assert cp.reads == 2 and cp.replaces == 1
    assert cp.profile['hosted']['hosted_room_peer_reservations'][0]['member_id'] == 'competitor'


def test_unknown_committed_receipt_no_second_capture_or_replace(cp, peers):
    cp.profile['hosted']['hosted_rooms'].append(room_row(members=[{'member_id': 'm1', 'profile': 'p1'}]))
    cp.replace_reply = 0, {}
    with pytest.raises(PersistenceError):
        peers.upsert_remote_run_receipt(placement='profile', receipt=contracts.RECEIPT, now=10)
    assert cp.reads == cp.replaces == 1
    assert len(cp.profile['hosted']['hosted_room_remote_runs']) == 1
    assert len(cp.profile['hosted']['hosted_room_work_records_source']) == 1


def _oracle(rows, tmp_path, monkeypatch):
    from tests._fixtures.persistence_sqlite.gateway._hosted_rooms_schema import _SCHEMA_DDL
    from tests._fixtures.persistence_sqlite.gateway import _hosted_work
    conn = _SQLITE_CONNECT(tmp_path / 'oracle.db')
    conn.row_factory = sqlite3.Row
    for statement in _SCHEMA_DDL:
        conn.execute(statement)
    # All domain tables are present on the CP. Build unused test-oracle tables
    # from the exact fixed field contract so optional-schema paths align.
    for table in graph.TABLES:
        columns = ','.join(f'"{k}" '+('TEXT' if kind.startswith('s') else 'REAL' if kind.startswith('f') else 'INTEGER')
                           for k, kind in table.columns.items())
        conn.execute(f'CREATE TABLE IF NOT EXISTS "{table.label}" ({columns})')
    # Initialize the original evidence tables with their actual PK/triggers,
    # not the generic test-only unused table definition above.
    for table in ('hosted_room_work_records_source', 'hosted_room_work_records_pending', 'hosted_room_work_records_invalid'):
        conn.execute(f'DROP TABLE "{table}"')
    _hosted_work.initialize(conn)
    for label, records in rows.items():
        for row in records:
            fields = ','.join(f'"{k}"' for k in row)
            conn.execute(f'INSERT INTO "{label}" ({fields}) VALUES ({",".join("?" for _ in row)})', list(row.values()))
    conn.commit()
    return conn


@pytest.mark.parametrize('scenario', ['valid', 'capacity', 'malformed_previous', 'missing_history', 'unsupported_task', 'bounds', 'disbanded'])
def test_real_sqlite_capture_oracle_matches_pure_savepoint_and_receipt(cp, peers, tmp_path, monkeypatch, scenario):
    from tests._fixtures.persistence_sqlite.gateway import _hosted_work
    rows = cp.profile['hosted']
    rows['hosted_rooms'].append(room_row(members=[{'member_id': 'm1', 'profile': 'p1'}]))
    if scenario == 'missing_history':
        rows['hosted_rooms'][0]['authority_epoch'] = 2
    if scenario == 'disbanded':
        rows['hosted_rooms'][0]['disbanded_at'] = 5
    if scenario == 'malformed_previous':
        rows['hosted_room_work_records_source'].append(dict(room_id='room', revision=1, digest='bad', record_json='notJSON',
            producer_gateway_id='gw', producer_epoch=1, disposition='current'))
    conn = _oracle(rows, tmp_path, monkeypatch)
    if scenario == 'capacity':
        monkeypatch.setattr(_hosted_work, 'MAX_STORE_BYTES', 1)
        monkeypatch.setattr(hosted_work, 'MAX_STORE_BYTES', 1)
    if scenario == 'bounds':
        monkeypatch.setattr(_hosted_work, 'MAX_RECEIPTS', 0)
        monkeypatch.setattr(hosted_work, 'MAX_RECEIPTS', 0)
    if scenario == 'unsupported_task':
        # No executable state can be invented from an unsupported payload.
        task = {key: None if kind.endswith('?') else 'bad' if kind.startswith('s') else 1
                for key, kind in next(t for t in graph.TABLES if t.label == 'hosted_room_driver_tasks').columns.items()}
        task.update(room_id='room', status='queued', payload_json='{}')
        rows['hosted_room_driver_tasks'].append(task)
        conn.execute('INSERT INTO hosted_room_driver_tasks VALUES ('+','.join('?' for _ in task)+')', list(task.values()))
        conn.commit()
    receipt = dataclasses.replace(contracts.RECEIPT, home_install_id='gw')
    values = {**dataclasses.asdict(receipt), 'created_at': 10.0, 'updated_at': 10.0}
    oracle_error = None
    try:
        conn.execute('BEGIN')
        fields = ','.join(values)
        conn.execute(f'INSERT INTO hosted_room_remote_runs ({fields}) VALUES ({",".join("?" for _ in values)})', list(values.values()))
        _hosted_work.capture_transition_locked(conn, 'room')
        conn.commit()
    except (contracts.HostedRoomError, contracts.AuthorityConflictError, AuthorityHistoryError) as exc:
        conn.rollback()
        oracle_error = type(exc)

    if oracle_error:
        with pytest.raises(oracle_error):
            peers.upsert_remote_run_receipt(placement='profile', receipt=receipt, now=10)
    else:
        peers.upsert_remote_run_receipt(placement='profile', receipt=receipt, now=10)
    for label in ('hosted_room_remote_runs', 'hosted_room_work_records_source'):
        expected = [dict(row) for row in conn.execute(f'SELECT * FROM "{label}"')]
        assert cp.profile['hosted'][label] == expected
    conn.close()


def test_receipt_capture_tied_sort_keys_match_actual_sqlite_index_order(cp, tmp_path, monkeypatch):
    from tests._fixtures.persistence_sqlite.gateway import _hosted_work
    rows = cp.profile['hosted']
    rows['hosted_rooms'].append(room_row(members=[{'member_id':'m1','profile':'p1'}]))
    for target in ('z', 'a'):
        receipt = dataclasses.replace(contracts.RECEIPT, home_install_id='gw', target_install_id=target)
        rows['hosted_room_remote_runs'].append({**dataclasses.asdict(receipt), 'created_at':1., 'updated_at':1.})
    conn = _oracle(rows, tmp_path, monkeypatch)
    try:
        expected = _hosted_work._capture_tasks(conn, 'room')
        assert hosted_work._capture_tasks(rows, 'room') == expected
    finally:
        conn.close()


def test_held_revokes_original_room_prefix_index_order(cp, peers):
    cp.profile['hosted']['hosted_rooms'].append(room_row())
    for member in ('z', 'a'):
        peers.hold_room_grant_revoke(placement='profile', room_id='room', member_id=member, target_url=member,
                                    grant=member, expires_at=100, now=1)
    assert [r['target_url'] for r in peers.held_room_grant_revokes(placement='profile', room_id='room', now=2)] == ['a', 'z']
