"""Existing whole worker consumers replayed through the pure implementation."""
import copy
import sqlite3

import pytest

from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.hygiene import CPHygiene
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.aurora.coordination_cp.workers import CPWorkerExecutions
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import test_worker_graph_callers as callers
from tests.persistence.aurora import worker_graph_helpers as helpers

isolated_cp = pure.isolated_cp
owned_graph = helpers.owned_graph
CLAIM = callers.CLAIM
_SQLITE_CONNECT = sqlite3.connect


@pytest.fixture
def cp(owned_graph, monkeypatch):
    def repositories(state):
        transaction = GraphTransaction(CoordinationClient(state.remote.transport, Owner('a'*32, '/fixture')), read_only=False)
        # The worker's handoff interactions here use only worker/authority rows.
        return transaction, CPWorkerExecutions(transaction), CPBindings(transaction), CPHygiene(transaction)
    monkeypatch.setattr(callers, 'repositories', repositories)
    monkeypatch.setattr('persistence.aurora.coordination_cp.workers.holder_process_is_dead', lambda h: False)
    return owned_graph


def test_existing_complete_worker_lifecycle_ledger_and_child_stream(cp):
    callers.test_public_worker_lifecycle_and_ledger_stream(cp)


def test_existing_binding_history_and_worker_lease_consumer(cp):
    callers.test_binding_history_and_worker_lease_share_fresh_graph(cp)


@pytest.mark.parametrize('field,value,reason', [('generation', 3, 'stale_generation'),
    ('session_id', 'foreign', 'permission_denied'), ('owner_epoch', 2, 'stale_epoch')])
def test_existing_conflict_assignment_revalidation(cp, field, value, reason):
    callers.test_conflict_refresh_rechecks_assignment(cp, field, value, reason)


def test_existing_competing_ledger_cut(cp):
    callers.test_conflict_refresh_observes_competing_ledger_completion(cp)


@pytest.mark.parametrize('operation', ['transcript.append', 'session.create', 'compression.history'])
def test_existing_remote_only_op_refusals_are_unchanged(cp, operation):
    callers.test_unported_worker_operations_refuse_without_publication(cp, operation)


@pytest.mark.parametrize('status,payload', [(200, {}), (200, None), (200, {'revisions': {}}),
    (200, {'revisions': dict.fromkeys(('metadata', 'authority', 'ledger', 'workers'), True)}),
    (200, b'not JSON'), (0, b''), (503, {'detail': 'unknown'}),
    (422, {'detail': {'reason': 'revision_conflict'}}), (409, {'detail': {'reason': 'storage_unavailable'}})])
def test_existing_committed_unknown_worker_receipt_is_not_replayed(cp, status, payload):
    callers.test_committed_unknown_ack_does_not_replay_public_worker(cp, status, payload)


@pytest.mark.parametrize('method,changes,reason', [
    ('register', {'session_id': 'foreign'}, 'admission_conflict'),
    ('register', {'generation': 3}, 'admission_conflict'),
    ('adopt', {'adoption_secret': 'wrong'}, 'permission_denied'),
    ('adopt', {'generation': 3}, 'stale_generation'), ('adopt', {'session_id': 'foreign'}, 'permission_denied')])
def test_existing_public_registration_adoption_guards(cp, method, changes, reason):
    callers.test_public_assignment_and_adoption_refusals(cp, method, changes, reason)


def test_existing_drop_pending_receipt_and_ledger_boundary(cp):
    callers.test_drop_pending_delivery_commits_receipt_and_ledger_together(cp)


@pytest.mark.parametrize('operation,payload', [('execution.finish', {'bad': True}),
    ('turn.acquire', {'holder': 'h', 'ttl_seconds': 0}),
    ('compression.cleanup', {'holder': 'h', 'target': 'foreign'}),
    ('unknown', {})])
def test_handler_failure_does_not_publish_any_clock_epoch_status_receipt(cp, operation, payload):
    _, repo, _, _ = callers.registered(cp)
    before = copy.deepcopy(cp.snapshot)
    count = cp.replaces
    with pytest.raises(AuthorityRefusal):
        repo.persist_operation(**(CLAIM | {'epoch': 2}), sequence=1, operation=operation, payload=payload)
    assert cp.snapshot == before and cp.replaces == count


@pytest.mark.parametrize('status', ['registered', 'running', 'unknown', 'terminal'])
def test_pending_event_missing_foreign_and_not_pending_are_none(cp, status):
    _, repo, _, _ = callers.registered(cp)
    assert repo.pending_delegation_event(execution_id='root', session_id='sid', delegation_id='missing') is None
    from tests.persistence.aurora.test_cp_delegations import delegation
    row = delegation()
    row.update(parent_session_id='sid', owner_execution_id='other')
    cp.snapshot['ledger']['delegations'].append(row)
    assert repo.pending_delegation_event(execution_id='root', session_id='sid', delegation_id='d') is None


def test_pure_worker_has_no_local_slot_and_all_handles_refuse_after_close(cp):
    transaction, repo, _, _ = callers.registered(cp)
    assert not hasattr(repo, '_local')
    transaction.close()
    for fn in (lambda: repo.has_live_worker(), lambda: repo.claim_origin(execution_id='root', session_id='sid'),
        lambda: repo.finish(**CLAIM, sequence=1)):
        with pytest.raises(PersistenceError):
            fn()


def oracle_outcome(fn):
    try:
        return 'ok', fn()
    except AuthorityRefusal as exc:
        return 'refused', exc.reason







