"""Whole policy public consumer file via typed CP snapshots and owned HTTP."""
from __future__ import annotations

import copy
import inspect
import sqlite3
from types import SimpleNamespace

import pytest

from persistence.aurora.coordination_cp.hosted_policy import CPHostedRoomPolicy
from persistence.aurora.coordination_cp.hosted_rooms import CPHostedRooms
from persistence.aurora.coordination_cp import hosted_policy_rows as policy
from persistence.core.errors import PersistenceError
from persistence.gateway.hosted_rooms import HostedRoomPolicyRepository, PolicyProjectionError
from tests._fixtures.persistence_sqlite.gateway.hosted_room_policy import SQLiteHostedRoomPolicyRepository
from tests.contracts.gateway import test_hosted_room_policy_contract as contracts
from tests.persistence.aurora import test_cp_hosted_graph as graph

isolated_cp = graph.isolated_cp
cp = graph.cp
_SQLITE_CONNECT = sqlite3.connect
CONTRACTS = [(name, fn) for name, fn in vars(contracts).items() if name.startswith('test_')]


def store(cp):
    return SimpleNamespace(hosted_room_policy=CPHostedRoomPolicy(cp.single, cp.shared_tx),
                           hosted_rooms=CPHostedRooms(cp.graph, cp.shared_tx, cp.transfer))


@pytest.mark.parametrize('name,case', CONTRACTS, ids=[name for name, _ in CONTRACTS])
def test_entire_existing_policy_contract(cp, name, case):
    owned = store(cp)
    args = dict(backend=SimpleNamespace(open=lambda scope: owned), scope_a='a', scope_b='b')
    case(**{k: args[k] for k in inspect.signature(case).parameters})


def test_every_public_policy_signature_preserved(cp):
    for contract in (HostedRoomPolicyRepository, SQLiteHostedRoomPolicyRepository):
        for name, fn in vars(contract).items():
            if name.startswith('_') or not callable(fn):
                continue
            actual = inspect.signature(getattr(CPHostedRoomPolicy, name))
            expected = inspect.signature(fn)
            assert list(actual.parameters) == list(expected.parameters)
            for key, param in expected.parameters.items():
                assert actual.parameters[key].kind == param.kind
                assert actual.parameters[key].default == param.default


@pytest.mark.parametrize('placement', ['profile', 'shared'])
@pytest.mark.parametrize('kind', ['readonly', 'closed', 'unready', 'unknown'])
def test_policy_refusals_never_use_sqlite(cp, placement, kind):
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
        store(cp).hosted_room_policy.snapshot(placement=placement, room_id='room', latest_seq=0)
    assert cp.reads == (1 if kind in ('unready', 'unknown') else 0)
    assert cp.replaces == (1 if kind == 'unknown' else 0)


def test_projection_page_failure_rolls_back_all_events_but_retains_prior_boundaries(cp, monkeypatch):
    owned = store(cp)
    contracts._room(owned)
    contracts._user(owned, 'u1')
    contracts._user(owned, 'u2')
    original = policy.apply_event
    def fail(rows, event):
        original(rows, event)
        if event['seq'] == 2:
            raise PolicyProjectionError('injected page failure')
    monkeypatch.setattr(policy, 'apply_event', fail)
    with pytest.raises(PolicyProjectionError, match='injected'):
        owned.hosted_room_policy.snapshot(placement='profile', room_id='room', latest_seq=2)
    rows = cp.profile['hosted']
    assert rows[policy.PREFIX+'events'] == rows[policy.PREFIX+'threads'] == rows[policy.PREFIX+'transcript'] == []
    assert rows[policy.PREFIX+'capacity'] == [dict(singleton=1, max_active_events=64)]
    assert rows[policy.PREFIX+'cursors'] == [dict(room_id='room', through_seq=0, stopped_through_seq=0, updated_at=0.0)]


def test_conflict_refreshes_cursor_before_any_duplicate_projection(cp):
    owned = store(cp)
    contracts._room(owned)
    contracts._user(owned, 'u1')
    # Prime preparation and cursor, then compete on the page publication.
    owned.hosted_room_policy.snapshot(placement='profile', room_id='room', latest_seq=0)
    writes = cp.replaces
    # Avoid a nested HTTP read from the owned server's callback.
    event = contracts._logged(owned, 1)[0]
    def compete(state, body):
        if state.replaces == writes+2:
            state.profile['revisions']['hosted'] += 1
            rows = state.profile['hosted']
            policy.apply_event(rows, event)
            rows[policy.PREFIX+'cursors'][0].update(through_seq=1, updated_at=100.0)
    cp.before_replace = compete
    assert owned.hosted_room_policy.snapshot(placement='profile', room_id='room', latest_seq=1).events == (event,)
    assert len(cp.profile['hosted'][policy.PREFIX+'events']) == 1
    assert cp.replaces == writes+3


def test_unknown_page_commit_stops_after_single_publication(cp):
    owned = store(cp)
    contracts._room(owned)
    contracts._user(owned, 'u1')
    owned.hosted_room_policy.snapshot(placement='profile', room_id='room', latest_seq=0)
    before = cp.replaces
    def unknown(state, body):
        if state.replaces == before+2:
            state.replace_reply = 0, {}
    cp.before_replace = unknown
    with pytest.raises(PersistenceError):
        owned.hosted_room_policy.snapshot(placement='profile', room_id='room', latest_seq=1)
    assert cp.replaces == before+2
    assert len(cp.profile['hosted'][policy.PREFIX+'events']) == 1
    assert cp.profile['hosted'][policy.PREFIX+'cursors'][0]['through_seq'] == 1


def test_bad_publication_identity_raises_without_writes_after_prepare(cp):
    owned = store(cp)
    contracts._room(owned)
    contracts._user(owned, 'u1')
    contracts._append(owned, 'dterminal:abc', 'turn.failed', dict(thread_id='t1', discussion_event_id='u1', task_id='wrong'))
    owned.hosted_room_policy.publication_exists(placement='profile', room_id='room', task_id='x', status='failed', execution_generation=0)
    before, writes = copy.deepcopy(cp.profile), cp.replaces
    with pytest.raises(PolicyProjectionError, match='receipt identity changed'):
        owned.hosted_room_policy.events_for_task(placement='profile', room_id='room', source_event_seq=1, task_id='dtask:abc')
    assert cp.profile == before and cp.replaces == writes

def test_second_handle_capacity_increase_visible_to_already_prepared_handle(cp):
    owned = store(cp)
    contracts._room(owned)
    contracts._user(owned, 'u1')
    for n in range(65):
        contracts._append(owned, f'assign-{n}', 'room.assignment', dict(thread_id='t1', discussion_event_id='u1'))
    owned.hosted_room_policy.publication_exists(placement='profile', room_id='room', task_id='x', status='failed', execution_generation=0)
    other = CPHostedRoomPolicy(cp.single, cp.shared_tx)
    assert len(other.snapshot(placement='profile', room_id='room', latest_seq=66, max_active_events=128).events) == 66
    error = None
    try:
        events = owned.hosted_room_policy.snapshot(placement='profile', room_id='room', latest_seq=66).events
    except PolicyProjectionError as exc:
        error, events = str(exc), ()
    assert error is None
    assert len(events) == 66
    assert cp.profile['hosted'][policy.PREFIX+'capacity'] == [dict(singleton=1, max_active_events=128)]

def test_transcript_rebuild_retains_publications_log_and_other_tables(cp, monkeypatch):
    owned = store(cp)
    contracts._room(owned)
    contracts._user(owned, 'u1')
    owned.hosted_room_policy.snapshot(placement='profile', room_id='room', latest_seq=1)
    rows = cp.profile['hosted']
    rows[policy.PREFIX+'transcript_state'][0]['schema_version'] = 4
    rows[policy.PREFIX+'publications'].append(dict(room_id='room', task_id='old', kind='turn.failed', execution_generation=0, seq=1))
    rows[policy.PREFIX+'threads'][0]['discussion_event_id'] = 'stale'
    log = copy.deepcopy(rows['hosted_room_events'])
    result = owned.hosted_room_policy.snapshot(placement='profile', room_id='room', latest_seq=1)
    assert len(result.events) == 1 and result.events[0]['event_id'] == 'u1'
    assert cp.profile['hosted'][policy.PREFIX+'transcript_state'] == [dict(room_id='room', schema_version=5)]
    assert cp.profile['hosted'][policy.PREFIX+'publications'] == [dict(room_id='room', task_id='old', kind='turn.failed', execution_generation=0, seq=1)]
    assert cp.profile['hosted']['hosted_room_events'] == log

@pytest.mark.parametrize('scenario', ['settlement', 'continue', 'stop', 'late'])
def test_real_sqlite_policy_oracle_entire_projection_rows(cp, tmp_path, scenario):
    from tests._fixtures.persistence_sqlite.gateway import hosted_room_policy as original
    from tests._fixtures.persistence_sqlite.gateway._hosted_rooms_schema import _SCHEMA_DDL
    from persistence.aurora.coordination_cp.hosted_events import event_view
    owned = store(cp)
    contracts._room(owned)
    contracts._user(owned, 'u1')
    contracts._append(owned, 'm1', 'message.member', dict(thread_id='t1', discussion_event_id='u1', member_id='m1'))
    contracts._append(owned, 's1', 'turn.settled', dict(thread_id='t1', discussion_event_id='u1', member_id='m1', task_id='task', message_event_id='m1'))
    if scenario in ('continue', 'late'):
        contracts._append(owned, 'close', 'room.activity', dict(thread_id='t1', discussion_event_id='u1'))
        if scenario == 'late':
            contracts._user(owned, 'u2')
        contracts._append(owned, 'continue', 'room.continued', dict(thread_id='t1', discussion_event_id='u1'))
    if scenario == 'stop':
        contracts._append(owned, 'stop', 'room.stop_requested', {})
    source = copy.deepcopy(cp.profile['hosted'])
    latest = len(source['hosted_room_events'])
    actual = owned.hosted_room_policy.snapshot(placement='profile', room_id='room', latest_seq=latest)
    with _SQLITE_CONNECT(tmp_path / 'policy-oracle.db') as conn:
        conn.row_factory = sqlite3.Row
        for ddl in _SCHEMA_DDL:
            conn.execute(ddl)
        original._initialize_schema(conn, 64)
        for table in ('hosted_rooms', 'hosted_room_events'):
            for row in source[table]:
                conn.execute(f'INSERT INTO {table} ({",".join(row)}) VALUES ({",".join("?" for _ in row)})', tuple(row.values()))
        original._ensure_cursor_and_transcript(conn, 'room')
        for event in source['hosted_room_events']:
            original._apply_event(conn, event_view(event))
        conn.execute('UPDATE hosted_room_policy_cursors SET through_seq=?, updated_at=? WHERE room_id=?', (latest, 100.0, 'room'))
        for table in (t.label for t in graph.TABLES if t.label.startswith(policy.PREFIX)):
            expected = [dict(r) for r in conn.execute(f'SELECT * FROM {table}')]
            assert cp.profile['hosted'][table] == expected, table
        if actual.events:
            thread = conn.execute('SELECT * FROM hosted_room_policy_threads ORDER BY latest_user_seq, thread_id LIMIT 1').fetchone()
            expected_events = original._discussion_events(conn, room_id='room', thread_id=thread['thread_id'],
                discussion_event_id=thread['discussion_event_id'], bound_error='bound', max_active_events=64)
            assert actual.events == tuple(expected_events)
