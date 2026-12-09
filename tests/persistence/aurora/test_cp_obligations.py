"""Complete obligation facet through real HTTP, compared with disposable SQL oracle.

The one oracle connection is created from a captured test-only constructor;
production public calls execute with sqlite3.connect vetoed, including :memory:.
"""
from __future__ import annotations

import copy
import inspect
import random
import sqlite3
from types import SimpleNamespace

import pytest

from persistence.aurora.coordination_cp.obligations import CPObligations
from persistence.authority.coordination import OwnerStamp, RecordedOwner, RetryDue
from persistence.core.errors import PermanentStoreError, PersistenceError
from tests._fixtures.persistence_sqlite.gateway import _delivery_ledger as legacy
from tests.persistence.aurora import test_cp_routing as routing

isolated_cp = routing.isolated_cp
owned_graph = routing.owned_graph
cp_profile = routing.cp
SQL_ORACLE_CONNECT = sqlite3.connect
NOW = 100000000.0
OWNER = OwnerStamp(1234, 5678)
DEAD = RecordedOwner(3, 4)


@pytest.fixture
def cp(cp_profile, monkeypatch):
    monkeypatch.setattr('persistence.aurora.coordination_cp.obligations.time', SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(legacy, 'time', SimpleNamespace(time=lambda: NOW))
    cp_profile.obligations = CPObligations(cp_profile.transaction)
    return cp_profile


@pytest.fixture
def oracle():
    conn = SQL_ORACLE_CONNECT(':memory:')
    conn.row_factory = sqlite3.Row
    legacy._ensure_obligations_table(conn)
    class Oracle(legacy.DeliveryObligationVerbs):
        def _ledger_setup(self, fn):
            fn(conn)

        def _ledger_write(self, fn):
            with conn:
                return fn(conn)

        def _ledger_read(self, fn):
            return fn(conn)
    yield conn, Oracle()
    conn.close()


def seed(cp, oracle, rows):
    cp.snapshot['gateway']['obligations'] = copy.deepcopy(rows)
    conn, _ = oracle
    conn.execute('DELETE FROM delivery_obligations')
    for row in rows:
        conn.execute('INSERT INTO delivery_obligations VALUES (' + ','.join('?' for _ in row) + ')', tuple(row.values()))
    conn.commit()


def row(oid, **changes):
    return dict(obligation_id=oid, session_key='route', platform='telegram', chat_id='42', thread_id=None,
                content='reply', state='pending', attempts=0, created_at=NOW-10, updated_at=NOW-5,
                owner_pid=DEAD.pid, owner_started_at=DEAD.started_at, last_error=None, adapter_profile='default') | changes


def compare(cp, oracle, verb, **kwargs):
    before = copy.deepcopy(cp.snapshot)
    expected = getattr(oracle[1], verb)(**kwargs)
    actual = getattr(cp.obligations, verb)(**kwargs)
    assert actual == expected
    assert cp.snapshot['gateway']['obligations'] == [dict(r) for r in oracle[0].execute('SELECT * FROM delivery_obligations ORDER BY rowid')]
    for domain in ('metadata', 'authority', 'ledger', 'workers', 'topics', 'hygiene'):
        assert cp.snapshot[domain] == before[domain]
    return actual


def test_complete_public_facet_signatures():
    old = {n for n in vars(legacy.DeliveryObligationVerbs) if not n.startswith('_')}
    new = {n for n in vars(CPObligations) if not n.startswith('_')}
    assert old == new
    for name in old:
        assert inspect.signature(getattr(legacy.DeliveryObligationVerbs, name)) == inspect.signature(getattr(CPObligations, name))


@pytest.mark.parametrize('profile', [None, '', 'default', 'named', '  named  ', '   '])
@pytest.mark.parametrize('thread', [None, '', '0'])
def test_record_replace_order_and_crash_dedup(cp, oracle, profile, thread):
    seed(cp, oracle, [row('a'), row('keep')])
    args = dict(obligation_id='a', session_key='route', platform='telegram', chat_id=42, thread_id=thread, content='reply', adapter_profile=profile)
    compare(cp, oracle, 'record_delivery_obligation', **args, owner=OWNER)
    assert [r['obligation_id'] for r in cp.snapshot['gateway']['obligations']] == ['keep', 'a']
    compare(cp, oracle, 'record_crash_left_reply', **(args | {'obligation_id': 'new'}), since=NOW)
    compare(cp, oracle, 'record_crash_left_reply', **(args | {'obligation_id': 'new'}), since=NOW+1)
    compare(cp, oracle, 'record_crash_left_reply', **(args | {'obligation_id': 'new'}), since=NOW+1)


def test_retention_strict_boundary_priority_and_cap_atomic(cp, oracle):
    seed(cp, oracle, [row(str(i), state=('delivered', 'abandoned', 'pending')[i%3], updated_at=NOW-i) for i in range(506)]
         + [row('old', state='delivered', updated_at=NOW-legacy.OBLIGATION_RETENTION_SECONDS-1),
            row('boundary', state='delivered', updated_at=NOW-legacy.OBLIGATION_RETENTION_SECONDS)])
    compare(cp, oracle, 'record_delivery_obligation', obligation_id='new', session_key='k', platform='telegram', chat_id='c', thread_id=None, content='x', owner=OWNER)
    assert len(cp.snapshot['gateway']['obligations']) == 500


@pytest.mark.parametrize('verb', ['mark_obligation_attempting', 'mark_obligation_delivered', 'mark_obligation_failed'])
@pytest.mark.parametrize('oid', ['a', 'missing'])
def test_mark_states_truncation_and_missing(cp, oracle, verb, oid):
    seed(cp, oracle, [row('a')])
    args = {'obligation_id': oid} | ({'error': 'é'*700} if verb.endswith('failed') else {})
    compare(cp, oracle, verb, **args)


@pytest.mark.parametrize('state', ['pending', 'attempting', 'failed', 'delivered'])
@pytest.mark.parametrize('owner', [OWNER, OwnerStamp(1234, None), OwnerStamp(1234, 999), OwnerStamp(999, 5678)])
def test_release_exact_owner_state_attempt_floor(cp, oracle, state, owner):
    seed(cp, oracle, [row('a', state=state, owner_pid=OWNER.pid, owner_started_at=OWNER.started_at, attempts=1)])
    compare(cp, oracle, 'release_runtime_obligation_claim', obligation_id='a', error='x'*501, owner=owner)
    compare(cp, oracle, 'release_runtime_obligation_claim', obligation_id='a', owner=owner)


@pytest.mark.parametrize('profile', [None, '', 'default', 'named'])
@pytest.mark.parametrize('filters', ['all', 'platform', 'target', 'none'])
def test_recover_markers_adoption_stale_exhaustion_and_nullable_profile(cp, oracle, profile, filters):
    rows = [row('pending', adapter_profile=profile), row('attempting', state='attempting', adapter_profile=profile),
            row('failed', state='failed', last_error='network', adapter_profile=profile),
            row('floodwait', state='failed', last_error='flood_control:60', adapter_profile=profile),
            row('flooddue', state='failed', last_error='flood_control:5', adapter_profile=profile),
            row('stale', created_at=NOW-legacy.OBLIGATION_STALE_AFTER_SECONDS-1),
            row('exhausted', attempts=legacy.OBLIGATION_MAX_ATTEMPTS), row('live', owner_pid=OWNER.pid, owner_started_at=OWNER.started_at),
            row('boundary', created_at=NOW-legacy.OBLIGATION_STALE_AFTER_SECONDS), row('settled', state='delivered')]
    seed(cp, oracle, rows)
    options = {'all': {}, 'platform': {'deliverable_platforms': frozenset({'telegram'})},
               'target': {'deliverable_targets': frozenset({('telegram', 'default')})},
               'none': {'deliverable_platforms': frozenset()}}[filters]
    compare(cp, oracle, 'sweep_recoverable_obligations', owner=OWNER, dead_owners=frozenset({DEAD}), now=NOW, **options)
    compare(cp, oracle, 'list_obligation_owners')
    compare(cp, oracle, 'list_owned_failed_obligations', owner=OWNER)


@pytest.mark.parametrize('change', ['none', 'updated_at', 'attempts', 'last_error', 'owner_started_at', 'owner_pid', 'adapter_profile', 'state', 'platform'])
def test_runtime_due_fence_and_duplicate_due(cp, oracle, change):
    initial = row('a', state='failed', owner_pid=OWNER.pid, owner_started_at=OWNER.started_at, attempts=1, last_error='network')
    due = RetryDue(obligation_id='a', updated_at=initial['updated_at'], attempts=1, last_error='network', not_before=NOW)
    changes = {'none': {}, 'updated_at': {'updated_at': NOW}, 'attempts': {'attempts': 2}, 'last_error': {'last_error': 'other'},
               'owner_started_at': {'owner_started_at': 999}, 'owner_pid': {'owner_pid': 999}, 'adapter_profile': {'adapter_profile': 'other'},
               'state': {'state': 'pending'}, 'platform': {'platform': 'discord'}}
    seed(cp, oracle, [initial | changes[change]])
    compare(cp, oracle, 'list_runtime_retry_candidates', platform='telegram', owner=OWNER)
    result = compare(cp, oracle, 'sweep_failed_obligations_for_runtime', platform='telegram', owner=OWNER, now=NOW, due=[due, due])
    assert len(result) == (1 if change == 'none' else 0)


@pytest.mark.parametrize('seed_value', range(12))
def test_randomized_full_public_obligation_sequences(cp, oracle, seed_value):
    rng = random.Random(seed_value)
    seed(cp, oracle, [row(str(i), state=rng.choice(['pending', 'attempting', 'failed', 'delivered', 'abandoned']),
                          attempts=rng.randrange(5), adapter_profile=rng.choice([None, '', 'default', 'named']),
                          last_error=rng.choice([None, 'network', 'flood_control:5', 'flood_control:60']),
                          owner_pid=OWNER.pid if i%2 else DEAD.pid, owner_started_at=OWNER.started_at if i%2 else DEAD.started_at)
                      for i in range(10)])
    for _ in range(12):
        verb = rng.choice(['sweep_recoverable_obligations', 'mark_obligation_failed', 'mark_obligation_delivered', 'list_owned_failed_obligations', 'list_runtime_retry_candidates'])
        if verb == 'sweep_recoverable_obligations':
            compare(cp, oracle, verb, now=NOW, owner=OWNER, dead_owners=frozenset({DEAD}))
        elif verb.startswith('mark_'):
            compare(cp, oracle, verb, obligation_id=str(rng.randrange(11)))
        else:
            compare(cp, oracle, verb, owner=OWNER, **({'platform': 'telegram'} if verb.endswith('candidates') else {}))


@pytest.mark.parametrize('domain', routing.PROFILE_DOMAINS)
def test_fresh_conflict_rechecks_dead_owner_without_time_replay(cp, domain):
    cp.snapshot['gateway']['obligations'] = [row('a')]
    def compete(server, payload):
        if server.replaces == 1:
            server.snapshot['revisions'][domain] += 1
            server.snapshot['gateway']['obligations'][0].update(owner_pid=OWNER.pid, owner_started_at=OWNER.started_at)
    cp.before_replace = compete
    assert cp.obligations.sweep_recoverable_obligations(now=NOW, owner=OWNER, dead_owners=frozenset({DEAD})) == ()
    assert cp.replaces == cp.reads == 2
    assert cp.snapshot['gateway']['obligations'][0]['state'] == 'pending'


@pytest.mark.parametrize('status,payload', [(0, b''), (503, {'detail': 'unknown'}), (409, {'detail': {'reason': 'storage_unavailable'}}), (200, {})])
def test_unknown_outcome_no_replay(cp, status, payload):
    cp.replace_reply = status, payload
    with pytest.raises(PersistenceError):
        cp.obligations.mark_obligation_failed(obligation_id='a')
    assert cp.reads == cp.replaces == 1


def test_readonly_and_readiness_fail_closed(cp):
    cp.transaction.read_only = True
    with pytest.raises(PermanentStoreError):
        cp.obligations.mark_obligation_delivered(obligation_id='a')
    assert cp.requests == []
    cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable'}}
    with pytest.raises(PersistenceError):
        cp.obligations.list_obligation_owners()
    assert cp.replaces == 0
