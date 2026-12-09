"""Complete delegation public facet, real transport and disposable legacy oracle."""
from __future__ import annotations

import copy
import inspect
import json
import sqlite3
from dataclasses import replace

import pytest

from persistence.authority.coordination import (
    DELEGATION_CLAIM_STALE_SECONDS, DELEGATION_MAX_DELIVERY_ATTEMPTS, DELEGATION_ORPHAN_STALE_SECONDS,
    DELEGATION_REPLAY_MAX_AGE_SECONDS, DELEGATION_RETENTION_SECONDS, DelegationRecovery, OwnerStamp, RecordedOwner,
)
from persistence.authority.subagents import SubagentLimits, SubagentRecovery, SubagentState, SubagentWrite
from tests.persistence.aurora.legacy._coordination import AuroraCoordination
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
    owned_graph.legacy = AuroraCoordination(owned_graph.local)
    monkeypatch.setattr('persistence.aurora.coordination_cp.delegations.time.time', lambda: 42.0)
    return owned_graph


def result(call):
    try:
        return 'ok', call()
    except AuthorityRefusal as exc:
        return type(exc).__name__, exc.reason


def both(cp, monkeypatch, method, **kwargs):
    before = copy.deepcopy(cp.snapshot)
    with monkeypatch.context() as oracle:
        oracle.setattr(sqlite3, 'connect', _SQLITE_CONNECT)
        expected = result(lambda: getattr(cp.legacy, method)(**kwargs))
    changed = copy.deepcopy(cp.snapshot)
    cp.snapshot = before
    actual = result(lambda: getattr(cp.delegations, method)(**kwargs))
    assert actual == expected, (method, actual, expected)
    assert cp.snapshot == changed, method
    return actual[1]


def delegation(did='d', **values):
    return profile.row('async_delegations', delegation_id=did, origin_session='origin', origin_ui_session_id='ui',
        parent_session_id='parent', origin_session_id='', state='completed', dispatched_at=1.0, completed_at=2.0,
        updated_at=3.0, event_json='{"e":1}', result_json='{"result":1}', task_json='{}',
        delivery_state='pending', delivery_attempts=0, **values)


def seed(cp, **values):
    row = delegation(**values)
    cp.snapshot['ledger']['delegations'].append(row)
    return row


def test_complete_dispatch_delivery_lifecycle(cp, monkeypatch):
    dispatch = dict(delegation_id='d', origin_session='origin', origin_ui_session_id='ui', parent_session_id='parent',
        dispatched_at=1.0, owner=OwnerStamp(pid=100, started_at=200), task={'goal': 'g'}, origin_session_id='origin-sid')
    both(cp, monkeypatch, 'record_delegation_dispatch', **dispatch)
    both(cp, monkeypatch, 'record_delegation_dispatch', **dispatch)
    both(cp, monkeypatch, 'get_delegation', delegation_id='d')
    both(cp, monkeypatch, 'list_inflight_delegations')
    for index in (2, 1, 2):
        both(cp, monkeypatch, 'record_unit_child', delegation_id='d', entry={'task_index': index, 'text': str(index)})
    both(cp, monkeypatch, 'record_delegation_completion', delegation_id='d', state='completed', completed_at=20.0,
         event={'e': 2}, result={'result': 'text'})
    for method in ('get_delegation', 'list_inflight_delegations', 'has_replayable_completions', 'take_replayable_completions'):
        both(cp, monkeypatch, method, **({'delegation_id': 'd'} if method == 'get_delegation' else {}))
    for method, claim in (('claim_delivery', 'mine'), ('claim_delivery', 'other'), ('complete_delivery', 'other'),
                          ('defer_delivery', 'mine'), ('claim_delivery', 'mine'), ('release_delivery', 'mine'),
                          ('claim_delivery', 'mine'), ('complete_delivery', 'mine')):
        both(cp, monkeypatch, method, delegation_id='d', claim_id=claim)
    both(cp, monkeypatch, 'get_admitted_completion', delegation_id='d')
    both(cp, monkeypatch, 'reopen_admitted_completion', delegation_id='d')
    both(cp, monkeypatch, 'mark_delegation_delivered', delegation_id='d')
    both(cp, monkeypatch, 'list_finished_delegations', origin_ui_session_id='ui', now=42)
    both(cp, monkeypatch, 'delete_unscheduled_delegation', delegation_id='d')
    both(cp, monkeypatch, 'claim_delivery', delegation_id='missing', claim_id='mine')


@pytest.mark.parametrize('method', ['get_delegation', 'mark_delegation_delivered', 'reopen_admitted_completion',
    'get_admitted_completion', 'claim_delivery', 'release_delivery', 'defer_delivery', 'drop_delivery', 'complete_delivery',
    'delete_unscheduled_delegation', 'record_unit_child'])
def test_missing_rows(cp, monkeypatch, method):
    kwargs = {'delegation_id': 'missing'}
    if 'delivery' in method and method != 'mark_delegation_delivered':
        kwargs['claim_id'] = 'claim'
    if method == 'record_unit_child':
        kwargs['entry'] = {'task_index': 1}
    both(cp, monkeypatch, method, **kwargs)


@pytest.mark.parametrize('method', ['claim_delivery', 'release_delivery', 'defer_delivery', 'drop_delivery', 'complete_delivery',
    'mark_delegation_delivered', 'get_admitted_completion', 'reopen_admitted_completion'])
@pytest.mark.parametrize('case', ['pending', 'delivered', 'dropped', 'running', 'foreign-claim', 'null-claim-time',
    'claim-equal', 'claim-stale', 'cap', 'over-cap', 'no-event', 'old', 'null-completed', 'zero-times'])
def test_delivery_guards_exact_full_rows(cp, monkeypatch, method, case):
    row = seed(cp)
    if case in ('delivered', 'dropped'):
        row['delivery_state'] = case
    if case == 'running':
        row['state'] = 'running'
    if case in ('foreign-claim', 'null-claim-time', 'claim-equal', 'claim-stale'):
        row.update(delivery_claim='foreign' if case == 'foreign-claim' else 'mine',
            delivery_claimed_at=None if case == 'null-claim-time' else 42-DELEGATION_CLAIM_STALE_SECONDS-(case == 'claim-stale'))
    if case in ('cap', 'over-cap'):
        row.update(delivery_attempts=DELEGATION_MAX_DELIVERY_ATTEMPTS+(case == 'over-cap'), delivery_claim='mine')
    if case == 'no-event':
        row['event_json'] = None
    if case == 'old':
        row['completed_at'] = 41-DELEGATION_REPLAY_MAX_AGE_SECONDS
    if case == 'null-completed':
        row['completed_at'] = None
    if case == 'zero-times':
        row.update(completed_at=0.0, dispatched_at=0.0)
    kwargs = {'delegation_id': 'd'}
    if method in ('claim_delivery', 'release_delivery', 'defer_delivery', 'drop_delivery', 'complete_delivery'):
        kwargs['claim_id'] = 'mine'
    both(cp, monkeypatch, method, **kwargs)


@pytest.mark.parametrize('case', ['eligible', 'live', 'excluded', 'lost-excluded', 'equal-updated', 'equal-claim',
    'claimed-null', 'null-completed', 'old', 'at-age', 'cap', 'no-event', 'running', 'dropped'])
@pytest.mark.parametrize('method', ['list_orphan_completion_owners', 'list_orphan_completions',
    'list_orphan_completion_offers', 'sweep_orphaned_completions'])
def test_orphan_boundaries(cp, monkeypatch, case, method):
    now = 1000000.0
    row = seed(cp)
    row.update(owner_pid=100, owner_started_at=200, completed_at=now-10, updated_at=now-DELEGATION_ORPHAN_STALE_SECONDS-1)
    if case == 'equal-updated':
        row['updated_at'] = now-DELEGATION_ORPHAN_STALE_SECONDS
    if case in ('equal-claim', 'claimed-null'):
        row.update(delivery_claim='claim', delivery_claimed_at=None if case == 'claimed-null' else now-DELEGATION_CLAIM_STALE_SECONDS)
    if case == 'null-completed':
        row['completed_at'] = None
    if case in ('old', 'at-age'):
        row['completed_at'] = now-DELEGATION_REPLAY_MAX_AGE_SECONDS-(case == 'old')
    if case == 'cap':
        row['delivery_attempts'] = DELEGATION_MAX_DELIVERY_ATTEMPTS
    if case == 'no-event':
        row['event_json'] = None
    if case == 'running':
        row['state'] = 'running'
    if case == 'dropped':
        row['delivery_state'] = 'dropped'
    kwargs = dict(now=now)
    if method in ('list_orphan_completion_offers', 'sweep_orphaned_completions'):
        kwargs.update(dead_owners=frozenset() if case == 'live' else frozenset({RecordedOwner(pid=100, started_at=200)}),
            exclude_ids=frozenset({'d'}) if 'excluded' in case else frozenset(),
            lost_ids=frozenset({'d'}) if case == 'lost-excluded' else frozenset())
    both(cp, monkeypatch, method, **kwargs)


@pytest.mark.parametrize('limit', [-1, 0, 1, 20])
@pytest.mark.parametrize('origin,parent', [('', ''), ('ui', ''), ('', 'parent'), ('other', 'parent'), ('ui', 'other')])
def test_finished_read_order_nulls_and_or_selectors(cp, monkeypatch, limit, origin, parent):
    for did, completed in [('z', 2.0), ('a', 4.0), ('null', None), ('tie', 4.0)]:
        cp.snapshot['ledger']['delegations'].append(delegation(did))
        cp.snapshot['ledger']['delegations'][-1]['completed_at'] = completed
    both(cp, monkeypatch, 'list_finished_delegations', origin_ui_session_id=origin, parent_session_id=parent, limit=limit, now=42)


@pytest.mark.parametrize('raw', ['{}', '{"auto_promised":true,"unit_id":"d"}',
    '{"auto_promised":"false","unit_id":"d"}', '{"auto_promised":"1yes","unit_id":"d"}',
    '{"auto_promised":true,"auto_gave_up":false,"unit_id":"d"}',
    "{auto_promised:1,unit_id:'d'}", '{"auto_promised":true,"unit_id":null}'])
def test_prune_protects_only_owed_units_and_literal_json_is_untouched(cp, monkeypatch, raw):
    row = seed(cp)
    row.update(delivery_state='delivered', updated_at=41-DELEGATION_RETENTION_SECONDS)
    cp.snapshot['ledger']['subagents'].append(profile.row('resumable_subagents', subagent_id='s', state='resumable',
        pinned=1, record_json=raw, created_at=1.0, updated_at=2.0))
    both(cp, monkeypatch, 'prune_delegation_ledger')


@pytest.mark.parametrize('did,raw', [('7', '{"auto_promised":true,"unit_id":7}'),
    ('1', '{"auto_promised":true,"unit_id":true}'),
    ('d', '{"auto_promised":"\\u00a01","unit_id":"d"}'),
    ('d', '{"auto_promised":"\\u001c1","unit_id":"d"}')])
def test_prune_sql_affinity_and_ascii_numeric_coercion(cp, monkeypatch, did, raw):
    row = seed(cp, did=did)
    row.update(delivery_state='delivered', updated_at=41-DELEGATION_RETENTION_SECONDS)
    cp.snapshot['ledger']['subagents'].append(profile.row('resumable_subagents', subagent_id='s', state='resumable',
        pinned=1, record_json=raw, created_at=1.0, updated_at=2.0))
    both(cp, monkeypatch, 'prune_delegation_ledger')


def test_prune_caps_match_actual_legacy(cp, monkeypatch):
    monkeypatch.setattr('tests.persistence.aurora.legacy._coordination.DELEGATION_MAX_RETAINED_TERMINAL', 4)
    monkeypatch.setattr('persistence.aurora.coordination_cp.delegations.DELEGATION_MAX_RETAINED_TERMINAL', 4)
    monkeypatch.setattr('tests.persistence.aurora.legacy._coordination.DELEGATION_MAX_DURABLE_PENDING', 2)
    monkeypatch.setattr('persistence.aurora.coordination_cp.delegations.DELEGATION_MAX_DURABLE_PENDING', 2)
    for i in range(9):
        cp.snapshot['ledger']['delegations'].append(delegation(str(i)))
        cp.snapshot['ledger']['delegations'][-1].update(updated_at=float(i), delivery_state='delivered' if i in (2, 4, 6) else 'pending')
    both(cp, monkeypatch, 'prune_delegation_ledger')


@pytest.mark.parametrize('case', ['match', 'wrong-state', 'wrong-owner', 'missing', 'expired', 'limits'])
def test_two_ledger_boot_recovery_is_one_graph_cut(cp, monkeypatch, case):
    seed(cp).update(state='running')
    cp.snapshot['ledger']['subagents'].append(profile.row('resumable_subagents', subagent_id='s', state='running',
        pinned=1, owner_pid=100, owner_started_at=200, record_json='{}', created_at=1.0, updated_at=2.0))
    row = cp.snapshot['ledger']['subagents'][0]
    if case == 'wrong-state':
        row['state'] = 'resumable'
    if case == 'wrong-owner':
        row['owner_started_at'] = 201
    if case == 'missing':
        cp.snapshot['ledger']['subagents'].clear()
    write = SubagentWrite(state=SubagentState.RESUMABLE, pinned=True, stop_cause=None, owner_pid=None,
        owner_started_at=None, document={'auto_promised': True, 'state': 'drop', 'auto_claim': 'drop', 'name': 'é'},
        expires_at=20.0 if case == 'expired' else None)
    rec = DelegationRecovery(delegation_id='d', expected_state='running', expected_updated_at=3.0,
        completed_at=20.0, event={'e': 1}, result={'r': 2}, delivery='pending')
    both(cp, monkeypatch, 'recover_abandoned_delegations', recoveries=[rec],
        subagent_recoveries=[SubagentRecovery(subagent_id='s', owner_pid=100, owner_started_at=200, write=write)],
        limits=SubagentLimits(ttl_hours=0, max_resumable=0 if case == 'limits' else 1))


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


def test_exact_public_legacy_signatures():
    for name, fn in inspect.getmembers(CPDelegations, inspect.isfunction):
        if name.startswith('_'):
            continue
        assert list(inspect.signature(fn).parameters) == list(inspect.signature(getattr(AuroraCoordination, name)).parameters), name