"""Complete delegation public facet, real transport and CP-native assertions."""
from __future__ import annotations

import copy
import sqlite3

import pytest

from persistence.authority.coordination import (
    DELEGATION_REPLAY_MAX_AGE_SECONDS,
)
from persistence.aurora.coordination_cp.delegations import CPDelegations
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests.persistence.aurora import test_cp_profile_identity as profile
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE_CONNECT = sqlite3.connect
owned_graph = helpers.owned_graph
isolated_cp = pure.isolated_cp


@pytest.fixture
def cp(owned_graph, monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:4')
    owned_graph.transaction = GraphTransaction(CoordinationClient(owned_graph.remote.transport, Owner('a'*32, '/fixture')), read_only=False)
    owned_graph.delegations = CPDelegations(owned_graph.transaction)
    monkeypatch.setattr('persistence.aurora.coordination_cp.delegations.time.time', lambda: 42.0)
    return owned_graph


def result(call):
    try:
        return 'ok', call()
    except AuthorityRefusal as exc:
        return type(exc).__name__, exc.reason




def delegation(did='d', **values):
    return profile.row('async_delegations', delegation_id=did, origin_session='origin', origin_ui_session_id='ui',
        parent_session_id='parent', origin_session_id='', state='completed', dispatched_at=1.0, completed_at=2.0,
        updated_at=3.0, event_json='{"e":1}', result_json='{"result":1}', task_json='{}',
        delivery_state='pending', delivery_attempts=0, **values)


def seed(cp, **values):
    row = delegation(**values)
    cp.snapshot['ledger']['delegations'].append(row)
    return row




















@pytest.mark.parametrize('domain', ['metadata', 'authority', 'ledger', 'workers'])
def test_all_clock_conflicts_retry_with_fresh_row(cp, domain):
    seed(cp)
    def conflict(state, body):
        state.before_replace = None
        state.snapshot['revisions'][domain] += 1
        state.snapshot['ledger']['delegations'][0]['delivery_state'] = 'delivered'
    cp.before_replace = conflict
    assert not cp.delegations.claim_delivery(delegation_id='d', claim_id='mine')
    assert cp.reads == 2 and cp.replaces == 2
    assert cp.snapshot['ledger']['delegations'][0]['delivery_attempts'] == 0


@pytest.mark.parametrize('reply', [(0, {}), (200, b'{broken'), (503, {'detail': 'unavailable'})])
def test_unknown_http_outcomes_are_never_replayed(cp, reply):
    seed(cp)
    cp.replace_reply = reply
    with pytest.raises(PersistenceError):
        cp.delegations.claim_delivery(delegation_id='d', claim_id='mine')
    assert cp.reads == cp.replaces == 1
    assert cp.snapshot['ledger']['delegations'][0]['delivery_attempts'] == 1


@pytest.mark.parametrize('domain', ['metadata', 'authority', 'ledger', 'workers'])
def test_domain_readiness_refuses_instead_of_empty(cp, domain):
    cp.read_reply = (409, {'detail': {'reason': 'storage_unavailable', 'domain': domain}})
    with pytest.raises(AuthorityRefusal):
        cp.delegations.list_inflight_delegations()
    assert cp.replaces == 0


def test_bad_event_rolls_back_earlier_replay_drop(cp):
    old = seed(cp)
    old['completed_at'] = 41-DELEGATION_REPLAY_MAX_AGE_SECONDS
    cp.snapshot['ledger']['delegations'].append(delegation('later'))
    cp.snapshot['ledger']['delegations'][-1]['event_json'] = '{bad'
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(ValueError):
        cp.delegations.take_replayable_completions()
    assert cp.snapshot == before and cp.replaces == 0


def test_recovery_late_failure_does_not_publish_subagent_or_delegation(cp, monkeypatch):
    seed(cp).update(state='running')
    from persistence.aurora.coordination_cp import subagent_rows
    def fail_after_subagent(state, recoveries, limits, now):
        state.ledger['subagents'].append(profile.row('resumable_subagents', subagent_id='unpublished'))
        raise ValueError('late recovery failure')
    monkeypatch.setattr(subagent_rows, 'recover', fail_after_subagent)
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(ValueError, match='late recovery'):
        cp.delegations.recover_abandoned_delegations(recoveries=[])
    assert cp.snapshot == before and cp.replaces == 0


def test_read_only_closed_and_immutable_owner(cp):
    cp.transaction.read_only = True
    cp.delegations.list_inflight_delegations()
    with pytest.raises(PersistenceError):
        cp.delegations.claim_delivery(delegation_id='missing', claim_id='mine')
    with pytest.raises(AttributeError):
        cp.transaction.client.owner.install_id = 'b'*32
    cp.transaction.close()
    with pytest.raises(PersistenceError):
        cp.delegations.list_inflight_delegations()

