"""Whole public binding contract: real HTTP, SQL veto and disposable legacy oracle."""
from __future__ import annotations

import copy
import json
import sqlite3
from dataclasses import replace

import pytest

from persistence.authority.admissions import GateRefusal
from persistence.authority.bindings import NewApiBinding, NewSessionBinding, SessionBindingRepository, api_generation_id, local_session_id
from persistence.aurora._bindings import AuroraBindings
from persistence.aurora.coordination_cp.binding_rows import permanent_fence
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.core.errors import AuthorityRefusal, PersistenceError
from persistence.sqlite.authority._binding_history import BINDING_PREFIX
from persistence.sqlite.conversation._store.local import API_BINDING_PREFIX, API_DECLARED_PREFIX, POLICY_PREFIX
from persistence.sqlite.conversation._store.local_migration import LEGACY_PREFIX
from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX, VIEWER_CLOSE_PREFIX
from tests.persistence.aurora import test_cp_profile_identity as profile
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE_CONNECT = sqlite3.connect
isolated_cp = pure.isolated_cp
owned_graph = helpers.owned_graph


def spec(sid=None, **changes):
    sid = sid or local_session_id('p', 'u', 'r')
    entry = dict(session_id=sid, session_key='route', created_at='2026-01-01T00:00:00+00:00',
                 updated_at='2026-01-01T00:00:00+00:00', origin={'chat_id': sid, 'profile': 'p'})
    return NewSessionBinding(profile_id='p', principal_id='u', request_id='r', session_id=sid, route='route', entry=entry,
        policy=dict(source='cli', model='m', cwd=None, request_json='{"prompt":"hi"}'), created_source='cli', **changes)


def api(sid='api', route='api-route', source='api_server', declared='declared', title=None):
    entry = dict(spec(sid).entry, session_key=route)
    receipt = dict(profile_id='p', session_id=sid, route=route, entry=entry, storage_source=source,
                   declared_key=declared, room_identity=['i', 'r', 'm', 'p'], room_generation=2)
    return NewApiBinding(session_id=sid, route=route, storage_source=source, title=title, declared_key=declared,
        caller_key=None, origin={'user_id': 'u'}, entry=entry, receipt=receipt, started_at=10.0)


@pytest.fixture
def cp(owned_graph, monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:4')
    transaction = GraphTransaction(CoordinationClient(owned_graph.remote.transport, Owner('a'*32, '/fixture')), read_only=False)
    owned_graph.transaction = transaction
    owned_graph.bindings = CPBindings(transaction)
    owned_graph.legacy = AuroraBindings(owned_graph.local)
    monkeypatch.setattr('persistence.aurora.coordination_cp.bindings.time.time', lambda: 42.0)
    return owned_graph


def outcome(call):
    try:
        return 'ok', call()
    except AuthorityRefusal as exc:
        return type(exc).__name__, exc.reason


def both(cp, monkeypatch, method, *args, **kwargs):
    before = copy.deepcopy(cp.snapshot)
    with monkeypatch.context() as oracle:
        oracle.setattr(sqlite3, 'connect', _SQLITE_CONNECT)
        expected = outcome(lambda: getattr(cp.legacy, method)(*args, **kwargs))
    expected_state = copy.deepcopy(cp.snapshot)
    cp.snapshot = before
    actual = outcome(lambda: getattr(cp.bindings, method)(*args, **kwargs))
    assert actual == expected, (method, actual, expected)
    assert cp.snapshot == expected_state, method
    return actual[1]


def test_complete_public_lifecycle_against_actual_legacy_closures(cp, monkeypatch):
    binding = spec()
    sid = binding.session_id
    reserved = both(cp, monkeypatch, 'reserve', epoch=1, binding=binding, owner=None)
    assert reserved.created
    assert not both(cp, monkeypatch, 'reserve', epoch=1, binding=binding, owner=None).created
    for method, args, kwargs in [
        ('receipt', (sid,), {}), ('local_session_ids', (), {}), ('boot_session_ids', (), {}),
        ('binding_marks', (sid,), {'lineage_of': sid}), ('validate_lineage', (reserved.binding,), {}),
        ('restorable', (reserved.binding,), {}), ('compression_adoptable', (reserved.binding,), {}),
        ('handoff_head', (sid,), {}), ('lineage_owner', (sid,), {}), ('conversation_ids', (sid,), {}),
        ('target_has_history', (sid,), {}), ('list_lineages', (), {}), ('legacy_adoption_scan', (None,), {}),
        ('history_binding', (sid,), {}), ('declared_session', ('absent',), {}), ('api_binding', (sid,), {}),
        ('authorize_history', (), dict(session_id=sid, profile_id='p', subject='u', may_create=True, owner=None)),
        ('adopt_untracked_compression', (), dict(epoch=1, session_id=sid, expected=reserved.binding)),
    ]:
        both(cp, monkeypatch, method, *args, **kwargs)
    both(cp, monkeypatch, 'reset_target', epoch=2, parent_session_id=sid, entry=dict(binding.entry, session_id='child'))
    assert both(cp, monkeypatch, 'conversation_ids', 'child') == [sid, 'child']
    assert both(cp, monkeypatch, 'handoff_head', 'child') == (sid, 'child')
    assert both(cp, monkeypatch, 'target_has_history', sid)
    assert both(cp, monkeypatch, 'end_idle', epoch=2, session_id=sid, target_id='child', reason='idle') == 1
    assert both(cp, monkeypatch, 'boot_session_ids') == []
    both(cp, monkeypatch, 'bind_api', epoch=2, binding=api())
    both(cp, monkeypatch, 'bind_api', epoch=2, binding=api())
    assert both(cp, monkeypatch, 'api_binding', 'api').room_generation == 2
    assert both(cp, monkeypatch, 'declared_session', 'declared') == 'api'
    both(cp, monkeypatch, 'release_handed_off_receipts', epoch=2, lanes=frozenset({'telegram'}))
    assert both(cp, monkeypatch, 'quarantine_receipt', epoch=2, session_id=sid, reason='bad')
    assert not both(cp, monkeypatch, 'quarantine_receipt', epoch=2, session_id=sid)


@pytest.mark.parametrize('status', ['registered', 'running', 'unknown', 'terminal'])
def test_worker_reset_and_idle_join_same_graph(cp, monkeypatch, status):
    b = spec()
    cp.bindings.reserve(epoch=1, binding=b, owner=None)
    cp.snapshot['workers']['executions'].append(helpers.execution(sid=b.session_id, status=status))
    both(cp, monkeypatch, 'reset_target', epoch=1, parent_session_id=b.session_id, entry=dict(b.entry, session_id='child'))
    both(cp, monkeypatch, 'end_idle', epoch=1, session_id=b.session_id, target_id=b.session_id, reason='idle')


@pytest.mark.parametrize('case', ['retired', 'target', 'route', 'legacy-mismatch', 'same-legacy', 'request-mismatch',
                                  'bad-receipt', 'receipt-list', 'env'])
def test_reservation_refusals_and_legacy_adoption(cp, monkeypatch, case):
    b = spec()
    sid = b.session_id
    if case == 'retired':
        cp.snapshot['authority']['receipts'].append(dict(key=RETIRED_PREFIX+sid, value='{}'))
    if case == 'target':
        cp.snapshot['authority']['targets'].append(profile.row('binding_targets', session_id=sid, owner_id=sid))
    if case == 'route':
        cp.snapshot['authority']['routing'].append(profile.row('gateway_routing', scope='', session_key=b.route, entry_json='{}'))
    if case in ('legacy-mismatch', 'same-legacy'):
        b = spec(legacy_session_id=sid)
        cp.snapshot['authority']['receipts'].append(dict(key=LEGACY_PREFIX+sid, value=sid if case == 'same-legacy' else 'foreign'))
    if case in ('bad-receipt', 'receipt-list'):
        cp.snapshot['authority']['receipts'].append(dict(key=POLICY_PREFIX+sid, value='bad' if case == 'bad-receipt' else '[]'))
    if case == 'request-mismatch':
        cp.bindings.reserve(epoch=1, binding=b, owner=None)
        b = replace(b, route='different')
    if case == 'env':
        b = replace(b, policy=dict(b.policy, client_env_json='{}'))
    both(cp, monkeypatch, 'reserve', epoch=1, binding=b, owner=None)


@pytest.mark.parametrize('case', ['retired', 'source', 'declared', 'title', 'other-title', 'held', 'stale'])
def test_api_conflicts_roll_back_declared_route_target_and_epoch(cp, monkeypatch, case):
    b = api(source='bot_room', title='room') if 'title' in case else api()
    if case == 'retired':
        cp.snapshot['authority']['receipts'].append(dict(key=RETIRED_PREFIX+b.session_id, value='{}'))
    if case == 'source':
        cp.snapshot['authority']['targets'].append(profile.row('binding_targets', session_id=b.session_id, source='foreign'))
    if case == 'declared':
        cp.snapshot['authority']['receipts'].append(dict(key=API_DECLARED_PREFIX+b.declared_key, value='other'))
    if case == 'title':
        cp.snapshot['authority']['targets'].append(profile.row('binding_targets', session_id=b.session_id, source='bot_room', title='other'))
    if case == 'other-title':
        cp.snapshot['authority']['targets'].append(profile.row('binding_targets', session_id='other', title=b.title))
    if case == 'held':
        cp.snapshot['authority']['routing'].append(profile.row('gateway_routing', scope='', session_key=b.route, entry_json='{"session_id":"held"}'))
        cp.snapshot['authority']['receipts'].append(dict(key=API_BINDING_PREFIX+'held', value='{}'))
    if case == 'stale':
        cp.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=3, instance_id='i')]
    before = copy.deepcopy(cp.snapshot)
    result = both(cp, monkeypatch, 'bind_api', epoch=2, binding=b)
    assert result in ('not_found', 'permission_denied', 'admission_conflict', 'stale_epoch')
    assert cp.snapshot == before


@pytest.mark.parametrize('raw', [
    '{ "expires" : true, "number":1.00e+02, "x":"\\u0061" }',
    '{"expir\\u0065s":1,"expires":2,"x":{"expires":3}}',
    '[{"expires":1}]', '"expires"', 'null', '{"x":[1,2],"expires":false}',
    '{"expires":null}', '{"expires":true, "nested":'+ '['*999+'0'+']'*999+'}',
    '{expires:true}', 'bad', '{"expires":1,"x":2}\x00ignored',
    '[{"expires":1}]\x00ignored', '"expires"\x00ignored',
    '{"expires":"before\x00after"}',
])
def test_permanent_fence_exact_sqlite_text_oracle(monkeypatch, raw):
    with _SQLITE_CONNECT(':memory:') as conn:
        valid = conn.execute('SELECT json_valid(?)', (raw,)).fetchone()[0]
        expected = conn.execute("SELECT json_remove(?, '$.expires')", (raw,)).fetchone()[0] if valid else raw
    assert permanent_fence(raw) == expected


def test_passed_fences_kept_atomically_and_late_conflict_rolls_back(cp, monkeypatch):
    base = 'api'
    successor = api_generation_id(base, 2)
    cp.snapshot['authority']['receipts'] = [dict(key=RETIRED_PREFIX+api_generation_id(base, n),
        value='{ "expires":true,"n":1.00e+2 }') for n in range(2)]
    both(cp, monkeypatch, 'bind_api', epoch=2, binding=api(successor), walked_from=base)
    assert all('expires' not in r['value'] for r in cp.snapshot['authority']['receipts'][:2])
    cp.snapshot['authority']['receipts'][0]['value'] = '{"expires":true}'
    before = copy.deepcopy(cp.snapshot)
    both(cp, monkeypatch, 'bind_api', epoch=2, binding=api('different'), walked_from=base)
    assert cp.snapshot == before


@pytest.mark.parametrize('domain', helpers.DOMAINS)
def test_conflict_rechecks_epoch_and_gate_without_replaying_host_effects(cp, domain):
    calls = []
    def gate():
        calls.append(len(calls))
        return None if len(calls) == 1 else GateRefusal('session_busy')
    def concurrent(state, body):
        if state.replaces == 1:
            state.snapshot['revisions'][domain] += 1
    cp.before_replace = concurrent
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(AuthorityRefusal, match='session_busy'):
        cp.bindings.bind_api(epoch=1, binding=api(), gate=gate)
    assert calls == [0, 1] and cp.reads == 2 and cp.replaces == 1
    assert {k: v for k, v in cp.snapshot.items() if k != 'revisions'} == {k: v for k, v in before.items() if k != 'revisions'}


def test_stale_epoch_precedes_gate_observation(cp):
    cp.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=2, instance_id='i')]
    def forbidden():
        pytest.fail('gate observed before epoch fence')
    with pytest.raises(AuthorityRefusal, match='stale_epoch'):
        cp.bindings.bind_api(epoch=1, binding=api(), gate=forbidden)


@pytest.mark.parametrize('kind', ['disconnect', '503', 'readiness', 'read-only', 'closed'])
def test_no_fallback_or_unknown_outcome_retry(cp, kind):
    if kind == 'disconnect':
        cp.replace_reply = (0, b'')
    if kind == '503':
        cp.replace_reply = (503, {'detail': 'unknown'})
    if kind == 'readiness':
        cp.read_reply = (409, {'detail': {'reason': 'domain_not_ready'}})
    if kind == 'read-only':
        cp.transaction.read_only = True
    if kind == 'closed':
        cp.transaction.close()
    with pytest.raises(PersistenceError):
        cp.bindings.bind_api(epoch=1, binding=api())
    assert cp.replaces == (1 if kind in ('disconnect', '503') else 0)


def test_public_contract_has_no_inherited_sql_methods(cp):
    expected = {name for name, item in vars(SessionBindingRepository).items() if callable(item) and not name.startswith('_')}
    assert expected <= vars(CPBindings).keys()
    assert not hasattr(cp.bindings, '_local') and not hasattr(cp.bindings, '_store')


def test_prepare_cannot_mutate_snapshot_and_close_fences_publication(cp):
    def prepare(observed):
        observed.authority['receipts'].append(dict(key='not-published', value='host'))
        return lambda state: len(state.authority['receipts'])
    assert cp.transaction.run_prepared(prepare, write=True) == 0
    assert cp.snapshot['authority']['receipts'] == []
    def closing(observed):
        cp.transaction.close()
        return lambda state: pytest.fail('closed reducer ran')
    with pytest.raises(PersistenceError):
        cp.transaction.run_prepared(closing, write=True)
    assert cp.replaces == 1

def test_index_order_fallback_and_boot_order_vs_insertion_order(cp, monkeypatch):
    cp.snapshot['authority']['receipts'] = [dict(key=POLICY_PREFIX+owner,
        value=json.dumps(dict(session_id=owner, lineage=[owner, 'child'], entry={'session_id': 'child'})))
        for owner in ('z', 'a')]
    assert both(cp, monkeypatch, 'lineage_owner', 'child') == 'a'
    both(cp, monkeypatch, 'conversation_ids', 'child')
    both(cp, monkeypatch, 'handoff_head', 'child')
    assert both(cp, monkeypatch, 'boot_session_ids') == ['a', 'z']
    # Explicit ORDER BY rowid operations must keep insertion order instead.
    assert both(cp, monkeypatch, 'local_session_ids') == ['z', 'a']


@pytest.mark.parametrize('case', ['success', 'foreign', 'get-error', 'put-error', 'readonly'])
def test_real_remote_session_adapter_without_local_facade(cp, control_plane, monkeypatch, case):
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.aurora._base import Context
    from persistence.aurora._transport import AuroraTransport
    import os

    transport = AuroraTransport(client=ControlPlaneClient(os.environ['HERMES_CONTROL_PLANE_URL'], token='fixture'))
    ctx = Context(transport, control_plane.scope, read_only=case == 'readonly')
    bindings = CPBindings(cp.transaction, ctx)
    b = spec()
    sid = b.session_id
    path = '/v1/sessions/'+sid
    if case == 'foreign':
        control_plane.sessions[sid] = control_plane.session_wire(sid, profile_name='foreign')
    elif case == 'get-error':
        control_plane.errors[('GET', path)] = (503, {'detail': 'unavailable'})
    elif case == 'put-error':
        control_plane.errors[('PUT', path)] = (503, {'detail': 'unknown outcome'})
    before = copy.deepcopy(cp.snapshot)
    try:
        if case != 'success':
            with pytest.raises(PersistenceError):
                bindings.reserve(epoch=1, binding=b, owner=None)
            assert cp.replaces == (1 if case == 'put-error' else 0)
            if case != 'put-error':
                assert cp.snapshot == before
            else:
                # Durable reservation is retained when the separate session
                # operation is uncertain; no graph rollback or hidden retry.
                assert bindings.receipt(sid).session_id == sid
                assert sum(m == 'PUT' for m, *_ in control_plane.calls) == 1
            return
        assert bindings.reserve(epoch=1, binding=b, owner=None).created
        row = control_plane.sessions[sid]
        assert row['profile_name'] == control_plane.scope.name
        assert row['model'] == 'm' and row['source'] == 'cli'
        assert row['metadata'] == dict(created_source='cli', user_id='u', session_key='route', chat_id=sid,
                                      chat_type='dm', origin=dict(b.entry['origin']))
        assert not bindings.reserve(epoch=1, binding=b, owner=None).created
        assert sum(m == 'PUT' for m, *_ in control_plane.calls) == 1
    finally:
        transport.close()


@pytest.mark.parametrize('case', ['legacy', 'fallback-encoded', 'raw-priority', 'malformed', 'null', 'mixed-lineage'])
def test_receipts_and_lineage_fallbacks(cp, monkeypatch, case):
    b = spec()
    sid = b.session_id
    reserved = cp.bindings.reserve(epoch=1, binding=b, owner=None)
    raw = cp.snapshot['authority']['receipts'][0]['value']
    if case == 'legacy':
        cp.snapshot = helpers.empty()
        cp.bindings.reserve(epoch=1, binding=spec('legacy', legacy_session_id='legacy'), owner=None)
        reserved = cp.bindings.receipt('legacy')
    if case == 'fallback-encoded':
        cp.snapshot['authority']['receipts'] = []
        cp.snapshot['metadata']['entries'].append(dict(key=POLICY_PREFIX+sid, value=raw))
    if case == 'raw-priority':
        cp.snapshot['metadata']['entries'].append(dict(key=POLICY_PREFIX+sid, value=json.dumps('bad fallback')))
    if case == 'malformed':
        cp.snapshot['authority']['receipts'][0]['value'] = 'bad'
    if case == 'null':
        cp.snapshot['authority']['receipts'][0]['value'] = None
    if case == 'mixed-lineage':
        payload = json.loads(raw)
        payload['lineage'] = [sid, 'child', 3, 'child']
        cp.snapshot['authority']['receipts'][0]['value'] = json.dumps(payload)
    for method, args, kwargs in [
        ('receipt', (sid,), {}), ('local_session_ids', (), {}), ('list_lineages', (), {}),
        ('lineage_owner', ('child',), {}), ('conversation_ids', ('child',), {}), ('handoff_head', ('child',), {}),
        ('binding_marks', (sid,), dict(lineage_of='child')), ('validate_lineage', (reserved.binding if case != 'legacy' else reserved,), {}),
    ]:
        both(cp, monkeypatch, method, *args, **kwargs)


def test_quarantine_history_release_and_boot_arms(cp, monkeypatch):
    b = spec()
    sid = b.session_id
    cp.bindings.reserve(epoch=1, binding=b, owner=None)
    cp.snapshot['authority']['receipts'] += [dict(key=LEGACY_PREFIX+sid, value=sid),
        dict(key=VIEWER_CLOSE_PREFIX+sid, value='x'), dict(key=BINDING_PREFIX+sid, value='u')]
    both(cp, monkeypatch, 'history_binding', sid)
    both(cp, monkeypatch, 'boot_session_ids')
    both(cp, monkeypatch, 'authorize_history', session_id=sid, profile_id='p', subject='other', may_create=False, owner=None)
    cp.snapshot['authority']['peers'] = [profile.row('routing_peers', session_id=sid, session_key='other-route', source='telegram')]
    handed = both(cp, monkeypatch, 'release_handed_off_receipts', epoch=1, lanes=frozenset({'telegram'}))
    assert handed == {sid: (sid, 'telegram')}
    assert cp.bindings.local_session_ids() == []
    assert cp.bindings.history_binding(sid) == 'u'
