"""Both whole driver consumer files on CP; reference-only corruption has a CP twin."""
from __future__ import annotations

import copy
import inspect
from types import SimpleNamespace

import pytest

from persistence.aurora.coordination_cp.hosted_driver import CPHostedRoomDriver
from persistence.aurora.coordination_cp.hosted_policy import CPHostedRoomPolicy
from persistence.aurora.coordination_cp.hosted_graph import HostedPlacementTransaction
from persistence.aurora.coordination_cp import hosted_work
from persistence.core.errors import PersistenceError
from persistence.gateway.hosted_rooms import HostedRoomDriverRepository, TaskConflictError, AuthorityHistoryError
from tests._fixtures.persistence_sqlite.gateway.hosted_room_driver import SQLiteHostedRoomDriverRepository
from tests.contracts.gateway import test_hosted_room_driver_contract as contracts
from tests.contracts.gateway import test_hosted_room_driver_recovery_contract as recovery
from tests.persistence.aurora import test_cp_hosted_graph as graph
from tests.persistence.aurora import test_cp_hosted_rooms as rooms

isolated_cp = graph.isolated_cp
cp = graph.cp
room_backend = rooms.backend
CONTRACTS = [(name, fn) for module in (contracts, recovery) for name, fn in vars(module).items() if name.startswith('test_')]


@pytest.fixture
def backend(cp, room_backend):
    for name in ('a', 'b'):
        tx = cp.single if name == 'a' else HostedPlacementTransaction(cp.other_client, placement='profile', read_only=False)
        owned = room_backend.open(name)
        owned.hosted_room_driver = CPHostedRoomDriver(tx, cp.shared_tx)
        owned.hosted_room_policy = CPHostedRoomPolicy(tx, cp.shared_tx)
    return room_backend


@pytest.mark.parametrize('name,case', CONTRACTS, ids=[name for name, _ in CONTRACTS])
def test_both_complete_existing_driver_files(cp, backend, name, case):
    args = dict(backend=backend, scope_a='a', scope_b='b', backend_name='cp')
    case(**{k: args[k] for k in inspect.signature(case).parameters})


def test_every_public_driver_signature_preserved(cp):
    for contract in (HostedRoomDriverRepository, SQLiteHostedRoomDriverRepository):
        for name, fn in vars(contract).items():
            if name.startswith('_') or not callable(fn):
                continue
            actual = inspect.signature(getattr(CPHostedRoomDriver, name))
            expected = inspect.signature(fn)
            assert list(actual.parameters) == list(expected.parameters), name
            for key, param in expected.parameters.items():
                assert actual.parameters[key].kind == param.kind, (name, key)
                assert actual.parameters[key].default == param.default, (name, key)


@pytest.mark.parametrize('placement', ['profile', 'shared'])
@pytest.mark.parametrize('kind', ['readonly', 'closed', 'unready', 'unknown'])
def test_driver_refusals_never_use_sqlite(cp, placement, kind):
    tx = cp.single if placement == 'profile' else cp.shared_tx
    if kind == 'readonly':
        tx.read_only = True
    elif kind == 'closed':
        tx.close()
    elif kind == 'unready':
        cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable'}}
    else:
        cp.replace_reply = 0, {}
    # recover writes even an empty valid room; unknown outcome tested on lease acquisition.
    from tests.persistence.aurora.test_cp_hosted_peers import room_row
    target = cp.profile['hosted'] if placement == 'profile' else cp.shared
    target['hosted_rooms'].append(room_row())
    with pytest.raises(PersistenceError):
        CPHostedRoomDriver(cp.single, cp.shared_tx).acquire_lease(placement=placement, room_id='room', gateway_id='gw',
            authority_epoch=1, process_generation='proc', ttl_seconds=10, now=10)
    assert cp.reads == (1 if kind in ('unready', 'unknown') else 0)
    assert cp.replaces == (1 if kind == 'unknown' else 0)


@pytest.mark.parametrize('damage', ['digest', 'payload'])
def test_cp_stored_payload_integrity_checked_on_all_reads(cp, backend, damage):
    store = backend.open('a')
    contracts._room(store)
    contracts._admit(store)
    row = cp.profile['hosted']['hosted_room_driver_tasks'][0]
    row['payload_digest' if damage == 'digest' else 'payload_json'] = '0'*64 if damage == 'digest' else '{"prompt":"x"}'
    for read in (lambda: store.hosted_room_driver.get_task(contracts._identity(), placement='profile'),
                 lambda: store.hosted_room_driver.list_tasks(placement='profile', room_id='room'),
                 lambda: store.hosted_room_driver.get_task_for_turn(contracts._identity(), placement='profile')):
        with pytest.raises(TaskConflictError):
            read()


def test_capture_history_failure_rolls_back_task_and_all_evidence(cp, backend, monkeypatch):
    store = backend.open('a')
    contracts._room(store)
    before, writes = copy.deepcopy(cp.profile), cp.replaces
    def fail(rows, room_id):
        rows['hosted_room_retired_ids'].append(dict(room_id='must-rollback', retired_at=1.0))
        raise AuthorityHistoryError('injected lineage failure')
    monkeypatch.setattr('persistence.aurora.coordination_cp.hosted_driver.capture_transition', fail)
    error = None
    try:
        contracts._admit(store)
    except AuthorityHistoryError as exc:
        error = str(exc)
    assert error == 'injected lineage failure'
    assert cp.profile == before and cp.replaces == writes


def test_unknown_started_attempt_is_not_replayed(cp, backend):
    store = backend.open('a')
    contracts._room(store)
    lease = contracts._lease(store)
    contracts._admit(store)
    before = cp.replaces
    cp.replace_reply = 0, {}
    with pytest.raises(PersistenceError):
        contracts._start(store, lease)
    assert cp.replaces == before+1
    row = cp.profile['hosted']['hosted_room_driver_tasks'][0]
    assert (row['status'], row['execution_generation']) == ('running', 1)
    assert len(cp.profile['hosted']['hosted_room_work_records_source']) == 1


def test_start_conflict_rechecks_cancel_generation_and_keeps_competitor(cp, backend):
    store = backend.open('a')
    contracts._room(store)
    lease = contracts._lease(store)
    contracts._admit(store)
    writes = cp.replaces
    def compete(state, body):
        if state.replaces == writes+1:
            state.profile['revisions']['hosted'] += 1
            state.profile['hosted']['hosted_room_driver_tasks'][0].update(status='cancelled', cancel_generation=1)
    cp.before_replace = compete
    with pytest.raises(contracts.StaleTaskError):
        contracts._start(store, lease)
    assert cp.replaces == writes+1
    assert cp.profile['hosted']['hosted_room_driver_tasks'][0]['status'] == 'cancelled'

@pytest.mark.parametrize('mismatch', [False, True])
def test_recovery_null_run_fence_has_sql_three_valued_behavior(cp, backend, mismatch):
    store = backend.open('a')
    contracts._room(store)
    lease = contracts._lease(store)
    contracts._admit(store)
    contracts._start(store, lease)
    row = cp.profile['hosted']['hosted_room_driver_tasks'][0]
    row['run_process_generation'] = None
    if mismatch:
        row['run_gateway_id'] = 'foreign'
    store.hosted_room_driver.recover_room(lease, placement='profile', now=120)
    assert cp.profile['hosted']['hosted_room_driver_tasks'][0]['status'] == ('indeterminate' if mismatch else 'running')


def test_expected_capture_refusal_restores_capture_only_and_returns_durable_task(cp, backend, monkeypatch):
    from session_rules.hosted_rooms import WorkRecordError
    store = backend.open('a')
    contracts._room(store)
    def fail(rows, **kwargs):
        rows['hosted_room_work_records_source'].clear()
        rows['hosted_room_work_records_pending'].clear()
        raise WorkRecordError('injected expected capture refusal')
    monkeypatch.setattr(hosted_work, 'capture', fail)
    task = contracts._admit(store)
    assert task['status'] == 'queued'
    assert task == store.hosted_room_driver.get_task(contracts._identity(), placement='profile')
    assert len(cp.profile['hosted']['hosted_room_driver_tasks']) == 1
    assert cp.profile['hosted']['hosted_room_work_records_source'] == []
