"""Owned HTTP public routing proofs; no assembly or production CP implied."""
from __future__ import annotations

import copy
import inspect
import json
from types import SimpleNamespace

import pytest

from persistence.aurora._routing import AuroraRouting
from persistence.aurora.coordination_cp.profile_graph import EXTRA_TABLES, PROFILE_DOMAINS, ProfileTransaction
from persistence.aurora.coordination_cp.routing import CPRouting
from persistence.aurora.coordination_cp.transaction import CoordinationClient, Owner
from persistence.authority.vocabulary import RETRY_HORIZON_S
from persistence.core.errors import PermanentStoreError, PersistenceError, StoreUnavailable
from persistence.gateway.routing import TOPIC_SCHEMA_META_KEY, NeverActivePrune, TopicAlreadyLinked
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.local_migration import LEGACY_PREFIX
from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX
from persistence.sqlite.gateway._routes import route_fence_key
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers
from tests.persistence.aurora.test_cp_profile_identity import row

isolated_cp = pure.isolated_cp
owned_graph = helpers.owned_graph


@pytest.fixture
def cp(owned_graph, monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:4')
    state = helpers.empty()
    for table in EXTRA_TABLES:
        state.setdefault(table.domain, {})[table.label] = []
    state['revisions'] = dict.fromkeys(PROFILE_DOMAINS, 0)
    owned_graph.snapshot = state
    owned_graph.transaction = ProfileTransaction(CoordinationClient(owned_graph.remote.transport, Owner('a'*32, '/fixture')), read_only=False)
    owned_graph.routing = CPRouting(owned_graph.transaction)
    monkeypatch.setattr('persistence.aurora.coordination_cp.routing.time', SimpleNamespace(time=lambda: 100000000.0))
    return owned_graph


def entry(sid):
    return json.dumps({'session_id': sid, 'extra': 'retained'})


def peer(cp, sid, **changes):
    cp.snapshot['authority']['peers'].append(row('routing_peers', session_id=sid, source='telegram',
                                               session_key='route', started_at=1.0, **changes))


def test_exact_public_api():
    old = {n for n in vars(AuroraRouting) if not n.startswith('_')}
    new = {n for n in vars(CPRouting) if not n.startswith('_')}
    # The existing portable verbs retain exact signatures. Selected replacement
    # is an additive physical-only verb, qualified separately over real CP TCP.
    assert old | {'replace_selected_routing_entries'} == new
    for name in old:
        assert inspect.signature(getattr(AuroraRouting, name)) == inspect.signature(getattr(CPRouting, name)), name


def test_routes_scope_raw_payload_replace_and_sweep(cp):
    r = cp.routing
    r.upsert_routing_entry('agent:p:x', ' {"session_id":"one"} ', routing_scope='a')
    r.upsert_routing_entry('agent:p:x', entry('two'), routing_scope='b')
    assert r.load_routing_entries(routing_scope='a') == {'agent:p:x': ' {"session_id":"one"} '}
    assert r.routing_entry_for_session('one') == {'session_id': 'one'}
    assert r.routing_entry_for_session('missing') is None
    assert r.replace_routing_entries({'': '{}', 'empty': '', 'new': entry('three')}, routing_scope='a') == set()
    assert r.load_routing_entries(routing_scope='a') == {'new': entry('three')}
    assert r.load_routing_entries(routing_scope='b') == {'agent:p:x': entry('two')}
    assert r.sweep_routing_entries_for_sessions(['three', 'three', None]) == 1
    assert r.sweep_routing_entries_for_sessions(['three']) == 0
    assert r.sweep_routing_entries_for_sessions([]) == 0
    assert r.load_routing_entries(routing_scope='a') == {}
    assert {path for path, _ in cp.requests} == {'/v1/coordination/profile-graph/read', '/v1/coordination/profile-graph/replace'}


@pytest.mark.parametrize('raw,secondary', [('bad JSON', True), ('null', True), ('{}', True),
    ('{"own":null}', True), ('{"own":false}', False), ('{"own":0}', False),
    ('{"own":""}', False), ('{"own":[]}', False), ('{"own":{}}', False), ('{"own":true}', False)])
def test_retired_marker_own_is_not_null_not_truth(cp, raw, secondary):
    cp.snapshot['authority']['receipts'] = [{'key': RETIRED_PREFIX+'s', 'value': raw}]
    assert cp.routing.route_retired('route', entry('s'))
    assert cp.routing.route_retired('agent:p:x', entry('s')) is secondary
    assert not cp.routing.route_retired('route', '{}')


@pytest.mark.parametrize('expires,expired', [(True, True), (1, True), (2, True), ('1tail', True),
    ('  -0.1x', True), ('1e2tail', True), ('0', False), ('false', False), (False, False),
    (None, False), ([], False), ({}, False), ('', False), ('0.0', False)])
@pytest.mark.parametrize('age', ['old', 'boundary', 'recent', 'null', 'text', 'array'])
def test_route_fence_sql_json_truth_and_comparison(cp, expires, expired, age):
    cutoff = 100000000.0 - RETRY_HORIZON_S
    retired = {'old': cutoff-1, 'boundary': cutoff, 'recent': cutoff+1,
               'null': None, 'text': '0', 'array': []}[age]
    cp.snapshot['authority']['receipts'] = [{'key': route_fence_key('p', 's'),
                                            'value': json.dumps({'expires': expires, 'retired_at': retired})}]
    assert cp.routing.route_retired('agent:p:x', entry('s')) is not (expired and age == 'old')
    assert not cp.routing.route_retired('route', entry('s'))


def test_fences_both_namespaces_reclaim_only_expiring_preserve_permanent(cp):
    r = cp.routing
    for key in ('route', 'agent:p:x', 'agent:q:x'):
        r.upsert_routing_entry(key, entry('s'))
    cp.snapshot['authority']['receipts'] = [
        {'key': route_fence_key('old', 'old'), 'value': '{"expires":true,"retired_at":0}'},
        {'key': route_fence_key('old', 'permanent'), 'value': '{"retired_at":0}'},
        {'key': 'not-a-fence', 'value': '{"expires":true,"retired_at":0}'}]
    r.fence_retired_routes(['s', 's', ''], namespace='p')
    assert r.load_routing_entries() == {'agent:q:x': entry('s')}
    assert r.route_retired('route', entry('s')) and r.route_retired('agent:p:x', entry('s'))
    assert not r.route_retired('agent:q:x', entry('s'))
    before = {x['key']: x['value'] for x in cp.snapshot['authority']['receipts']}
    assert route_fence_key('old', 'old') not in before
    assert route_fence_key('old', 'permanent') in before and 'not-a-fence' in before
    r.fence_retired_routes(['s'], namespace='p', expiring=['s'])
    after = {x['key']: x['value'] for x in cp.snapshot['authority']['receipts']}
    assert before == after
    r.fence_retired_routes(['sweep'], namespace='p', expiring=['sweep'])
    assert json.loads(cp.snapshot['authority']['receipts'][-1]['value'])['expires'] is True
    assert r.replace_routing_entries({'route': entry('s'), 'okay': entry('live')}) == {'route'}
    r.upsert_routing_entry('route', entry('s'))
    assert r.load_routing_entries() == {'okay': entry('live')}


@pytest.mark.parametrize('raw', ['{', '{"session_id":oops}'])
def test_bad_entry_refuses_before_publication(cp, raw):
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(PermanentStoreError):
        cp.routing.replace_routing_entries({'a': entry('s'), 'bad': raw})
    assert cp.snapshot == before and cp.replaces == 0


@pytest.mark.parametrize('raw', ['NaN', '{"session_id":NaN}', '{"session_id":null,"extra":NaN}'])
def test_json1_numeric_extension_is_not_strict_json_valid(cp, raw):
    cp.routing.upsert_routing_entry('route', raw)
    assert cp.routing.load_routing_entries() == {'route': raw}
    assert not cp.routing.route_retired('route', raw)


@pytest.mark.parametrize('raw,sid', [('-0.0', '0.0'), ('1.2345678901234567', '1.2345678901234567'),
    ('1.234567890123456', '1.234567890123456'), ('1e16', '10000000000000000.0'),
    ('1e17', '1.0e+17'), ('1e-5', '1.0e-05'), ('1' + '0'*400, 'Inf'),
    ('-1' + '0'*400, '-Inf')])
def test_bundled_json1_numeric_fence_key_regression(cp, raw, sid):
    cp.snapshot['authority']['receipts'] = [{'key': RETIRED_PREFIX+sid, 'value': '{}'}]
    entry_json = '{"session_id":' + raw + '}'
    assert cp.routing.route_retired('route', entry_json)
    cp.routing.upsert_routing_entry('route', entry_json)
    assert cp.routing.load_routing_entries() == {}


@pytest.mark.parametrize('raw,sid', [('null', None), ('[]', None), ('{}', None),
    ('{"session_id":null}', None), ('{"session_id":false}', '0'), ('{"session_id":1}', '1'),
    ('{"session_id":[]}', '[]'), ('{"session_id":{}}', '{}'),
    ('{"session_id":1.0}', '1.0'), ('{"session_id":1e20}', '1.0e+20'),
    ('{"session_id":"first","session_id":"second"}', 'first'),
    ('{"session_id": {"a": 1e2, "x":"a b"}}', '{"a":1e2,"x":"a b"}')])
def test_json_scalar_id_concatenation(cp, raw, sid):
    if sid is not None:
        cp.snapshot['authority']['receipts'] = [{'key': RETIRED_PREFIX+sid, 'value': '{}'}]
    assert cp.routing.route_retired('route', raw) is (sid is not None)


def test_peer_insert_update_compression_no_creation_receipt_release(cp):
    r = cp.routing
    r.record_session_peer('s', source='telegram', session_key='route', user_id='u', chat_id='c',
                          display_name='Name', origin_json='{"profile":"p"}', transport_profile='transport')
    initial = copy.deepcopy(cp.snapshot['authority']['peers'][0])
    assert initial['last_activity_at'] is None and initial['created_source'] == 'telegram'
    r.record_session_peer('s', source='discord', session_key='new', include_compression_ancestors=True)
    actual = cp.snapshot['authority']['peers'][0]
    assert actual['created_source'] == 'telegram' and actual['started_at'] == initial['started_at']
    assert actual['last_activity_at'] == 100000000.0 and actual['user_id'] is None
    assert actual['display_name'] == 'Name' and actual['origin_json'] == initial['origin_json']
    assert actual['transport_profile'] == 'transport'
    r.record_session_peer('missing', source='telegram', session_key='route', include_compression_ancestors=True)
    assert len(cp.snapshot['authority']['peers']) == 1
    cp.snapshot['authority']['receipts'] = [
        {'key': POLICY_PREFIX+'owner', 'value': json.dumps({'entry': {'session_id':'s'}, 'route':'old'})},
        {'key': LEGACY_PREFIX+'owner', 'value': 'raw'},
        {'key': POLICY_PREFIX+'malformed', 'value': '{'},
        {'key': POLICY_PREFIX+'keep', 'value': json.dumps({'entry': {'session_id':'s'}, 'route':'new'})}]
    r.record_session_peer('s', source='discord', session_key='new', include_compression_ancestors=True, messaging_lane=True)
    assert [x['key'] for x in cp.snapshot['authority']['receipts']] == [POLICY_PREFIX+'malformed', POLICY_PREFIX+'keep']


def test_peer_recovery_exact_fallback_reset_and_origin_ambiguity(cp):
    r = cp.routing
    peer(cp, 'one', user_id='u', chat_id='c', chat_type='private', origin_json='{"profile":"p"}')
    recovered = r.latest_session_for_peer(source='telegram', session_key='route')
    assert recovered.session.session_id == 'one' and recovered.has_messages is False
    assert r.latest_session_for_peer(source='telegram') is None
    assert r.latest_session_for_peer(source='telegram', session_key='changed', user_id='u', chat_id='c', chat_type='private').session.session_id == 'one'
    cp.snapshot['authority']['peers'].append(row('routing_peers', session_id='reset', source='telegram', session_key='route',
                                               ended_at=10.0, end_reason='session_reset', started_at=2.0))
    assert r.latest_session_for_peer(source='telegram', session_key='route') is None
    cp.snapshot['authority']['peers'][0]['last_activity_at'] = 11.0
    cp.snapshot['authority']['peers'][0].update(ended_at=12.0, end_reason='agent_close')
    assert r.latest_session_for_peer(source='telegram', session_key='route').session.session_id == 'one'
    cp.snapshot['authority']['peers'][0]['ended_at'] = None
    assert r.session_for_origin(platform='TELEGRAM', chat_id='c') == 'one'
    cp.snapshot['authority']['peers'].append(row('routing_peers', session_id='two', source='telegram', session_key='second',
                                               user_id='v', chat_id='c', started_at=5.0))
    assert r.session_for_origin(platform='telegram', chat_id='c') is None
    assert r.session_for_origin(platform='telegram', chat_id='c', user_id='u') == 'one'
    assert r.session_for_origin(platform='telegram', chat_id='c', user_id='missing') is None
    assert r.session_for_origin(platform='', chat_id='c') is None
    assert r.session_for_origin(platform='telegram', chat_id='') is None


def test_topics_public_lifecycle_and_schema_raw_mirror(cp, monkeypatch):
    r = cp.routing
    r.prepare_topic_storage()
    assert cp.snapshot['authority']['receipts'] == [{'key': TOPIC_SCHEMA_META_KEY, 'value': '3'}]
    assert cp.snapshot['metadata']['entries'] == [{'key': TOPIC_SCHEMA_META_KEY, 'value': '"3"'}]
    assert not r.is_topic_mode_enabled(chat_id='c', user_id='u')
    r.enable_topic_mode(chat_id='c', user_id='u', profile_name='  ', has_topics_enabled=True)
    first = copy.deepcopy(cp.snapshot['topics']['modes'][0])
    assert r.is_topic_mode_enabled(chat_id='c', user_id='u')
    assert not r.is_topic_mode_enabled(chat_id='c', user_id='other')
    monkeypatch.setattr('persistence.aurora.coordination_cp.routing.time', SimpleNamespace(time=lambda: 100000002.0))
    r.enable_topic_mode(chat_id='c', user_id='u')
    assert cp.snapshot['topics']['modes'][0]['activated_at'] == first['activated_at']
    assert cp.snapshot['topics']['modes'][0]['has_topics_enabled'] is None
    assert r.get_topic_binding(chat_id='c', thread_id='t') is None
    assert not r.bind_topic(chat_id='c', thread_id='t', user_id='u', session_key='route', session_id='s', expected_session_id='missing')
    assert r.bind_topic(chat_id='c', thread_id='t', user_id='u', session_key='route', session_id='s')
    binding = r.get_topic_binding(chat_id='c', thread_id='t')
    assert binding.session_id == 's' and binding.profile_name == 'default'
    assert r.get_topic_binding_for_session(session_id='s') == binding
    assert r.is_session_linked_to_topic(session_id='s')
    monkeypatch.setattr('persistence.aurora.coordination_cp.routing.time', SimpleNamespace(time=lambda: 100000004.0))
    assert r.bind_topic(chat_id='c', thread_id='t', user_id='u', session_key='new', session_id='new', expected_session_id='s')
    assert r.get_topic_binding(chat_id='c', thread_id='t').linked_at == binding.linked_at
    assert not r.is_session_linked_to_topic(session_id='s')
    r.bind_topic(chat_id='c', thread_id='t2', user_id='u', session_key='r2', session_id='s2')
    assert [x.thread_id for x in r.list_topic_bindings_for_chat(chat_id='c')] == ['t', 't2']
    r.disable_topic_mode(chat_id='c', clear_bindings=False)
    assert not r.is_topic_mode_enabled(chat_id='c', user_id='u')
    assert len(r.list_topic_bindings_for_chat(chat_id='c')) == 2
    r.enable_topic_mode(chat_id='c', user_id='u')
    assert r.delete_topic_binding(chat_id='c', thread_id='t') == 1
    assert r.is_topic_mode_enabled(chat_id='c', user_id='u')
    assert r.delete_topic_binding(chat_id='c', thread_id='t') == 0
    assert r.delete_topic_binding(chat_id='c', thread_id='t2') == 1
    assert not r.is_topic_mode_enabled(chat_id='c', user_id='u')
    r.bind_topic(chat_id='c', thread_id='t', user_id='u', session_key='route', session_id='s')
    r.disable_topic_mode(chat_id='c')
    assert r.list_topic_bindings_for_chat(chat_id='c') == ()


def test_topic_global_uniqueness_moves_and_failed_cas_atomic(cp):
    r = cp.routing
    r.bind_topic(chat_id='a', thread_id='1', user_id='u', session_key='r', session_id='s', profile_name='p')
    before = copy.deepcopy(cp.snapshot)
    for profile, move in [('p', False), ('q', True)]:
        with pytest.raises(TopicAlreadyLinked):
            r.bind_topic(chat_id='b', thread_id='2', user_id='u', session_key='r', session_id='s', profile_name=profile, move_session=move)
        assert cp.snapshot == before
    assert not r.bind_topic(chat_id='b', thread_id='2', user_id='u', session_key='r', session_id='s', profile_name='p', expected_session_id='wrong', move_session=True)
    assert r.get_topic_binding(chat_id='a', thread_id='1', profile_name='p') is not None
    assert r.bind_topic(chat_id='b', thread_id='2', user_id='u', session_key='r', session_id='s', profile_name='p', move_session=True)
    assert r.get_topic_binding(chat_id='a', thread_id='1', profile_name='p') is None


@pytest.mark.parametrize('domain', PROFILE_DOMAINS)
def test_every_clock_conflict_fresh_cut_time_outside_reducer(cp, domain, monkeypatch):
    calls = []
    def clock():
        calls.append(1)
        return 100000000.0
    monkeypatch.setattr('persistence.aurora.coordination_cp.routing.time', SimpleNamespace(time=clock))
    def compete(state, body):
        if state.replaces == 1:
            state.snapshot['revisions'][domain] += 1
            state.snapshot['authority']['receipts'].append({'key': RETIRED_PREFIX+'s', 'value':'{}'})
    cp.before_replace = compete
    assert cp.routing.replace_routing_entries({'route':entry('s')}) == {'route'}
    assert cp.reads == cp.replaces == 2
    assert len(calls) == 1
    assert cp.snapshot['revisions'] == {d: 2 if d == domain else 1 for d in PROFILE_DOMAINS}
    assert cp.routing.load_routing_entries() == {}


@pytest.mark.parametrize('status,payload', [(0, b''), (503, {'detail':'uncertain'}),
    (409, {'detail':{'reason':'storage_unavailable'}}), (200, {})])
def test_unknown_write_never_replayed(cp, status, payload):
    cp.replace_reply = status, payload
    with pytest.raises(PersistenceError):
        cp.routing.enable_topic_mode(chat_id='c', user_id='u')
    assert cp.reads == cp.replaces == 1


def test_no_session_orphan_prune_contract_and_handle_fences(cp):
    r = cp.routing
    assert not r.adopt_orphan('', 's') and not r.adopt_orphan('s', 's')
    assert not r.adopt_orphan('o', 'd')
    assert r.orphaned_sessions(max_gap_s=1) == ()
    assert r.never_active_keyed_sessions(older_than_days=0) == ()
    assert r.prune_never_active(older_than_days=0, media_root='unused') == NeverActivePrune(0, 0, 0, (), ())
    with pytest.raises(ValueError):
        r.never_active_keyed_sessions(older_than_days=-1)
    with pytest.raises(ValueError):
        r.prune_never_active(older_than_days=-1, media_root='unused')
    assert cp.requests == []
    cp.transaction.read_only = True
    with pytest.raises(PermanentStoreError):
        r.adopt_orphan('o', 'd')
    with pytest.raises(PermanentStoreError):
        r.prune_never_active(older_than_days=0, media_root='unused')
    with pytest.raises(PermanentStoreError):
        r.prepare_topic_storage()
    assert cp.requests == []
    cp.transaction.close()
    with pytest.raises(StoreUnavailable):
        r.orphaned_sessions()
    with pytest.raises(StoreUnavailable):
        r.load_routing_entries()


def test_noops_no_network_and_unrelated_graph_preserved(cp):
    r = cp.routing
    r.upsert_routing_entry('', '{}')
    r.upsert_routing_entry('route', '')
    r.record_session_peer('', source='x', session_key='route')
    r.record_session_peer('s', source='x')
    r.fence_retired_routes([], namespace='p')
    assert cp.requests == []
    before = copy.deepcopy(cp.snapshot)
    r.bind_topic(chat_id='c', thread_id='t', user_id='u', session_key='route', session_id='s')
    for domain in ('ledger', 'workers', 'hygiene', 'gateway'):
        assert cp.snapshot[domain] == before[domain]
    assert cp.snapshot['revisions'] == dict.fromkeys(PROFILE_DOMAINS, 1)
    for domain in PROFILE_DOMAINS:
        assert domain in cp.requests[-1][1]


@pytest.mark.parametrize('verb', [
    lambda r: r.upsert_routing_entry('route', '{}'),
    lambda r: r.replace_routing_entries({}),
    lambda r: r.fence_retired_routes(['s'], namespace='p'),
    lambda r: r.record_session_peer('s', source='x', session_key='route'),
    lambda r: r.sweep_routing_entries_for_sessions(['s']),
    lambda r: r.prepare_topic_storage(),
    lambda r: r.enable_topic_mode(chat_id='c', user_id='u'),
    lambda r: r.disable_topic_mode(chat_id='c'),
    lambda r: r.delete_topic_binding(chat_id='c', thread_id='t'),
    lambda r: r.bind_topic(chat_id='c', thread_id='t', user_id='u', session_key='route', session_id='s')])
def test_all_mutations_readonly_before_http(cp, verb):
    cp.transaction.read_only = True
    with pytest.raises(PermanentStoreError):
        verb(cp.routing)
    assert cp.requests == []


@pytest.mark.parametrize('domain', PROFILE_DOMAINS)
def test_missing_domain_refuses_instead_of_inferred_readiness(cp, domain):
    del cp.snapshot[domain]
    with pytest.raises(PermanentStoreError):
        cp.routing.prepare_topic_storage()
    assert cp.reads == 1 and cp.replaces == 0


def test_dead_cp_has_no_sqlite_or_local_file_fallback(tmp_path):
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.aurora._transport import AuroraTransport
    transport = AuroraTransport(client=ControlPlaneClient('http://127.0.0.1:4', token='owned-proof', timeout=0.1))
    try:
        routing = CPRouting(ProfileTransaction(CoordinationClient(transport, Owner('a'*32, str(tmp_path))), read_only=False))
        before = set(tmp_path.rglob('*'))
        with pytest.raises(PersistenceError):
            routing.upsert_routing_entry('route', '{}')
        assert set(tmp_path.rglob('*')) == before
    finally:
        transport.close()


def test_peer_null_empty_fallback_zero_activity_and_ascii_lower(cp):
    peer(cp, 'first', user_id=None, chat_id='c', chat_type='private', thread_id=None, last_activity_at=0.0)
    cp.snapshot['authority']['peers'].append(row('routing_peers', session_id='second', source='telegram',
        session_key='other', user_id='', chat_id='c', chat_type='private', thread_id='', started_at=0.5))
    recovered = cp.routing.latest_session_for_peer(source='telegram', session_key='missing', user_id='',
        chat_id='c', chat_type='private', thread_id='')
    assert recovered.session.session_id == 'second'
    cp.snapshot['authority']['peers'][0]['source'] = 'Ä'
    assert cp.routing.session_for_origin(platform='ä', chat_id='c') is None
    assert cp.routing.session_for_origin(platform='Ä', chat_id='c') == 'first'


def test_fallback_reset_fences_null_empty_peer_identity(cp):
    peer(cp, 'first', user_id=None, chat_id='c', chat_type='private', thread_id=None)
    cp.snapshot['authority']['peers'].append(row('routing_peers', session_id='reset', source='telegram',
        session_key='other', user_id='', chat_id='c', chat_type='private', thread_id='',
        started_at=2.0, ended_at=2.0, end_reason='daily'))
    assert cp.routing.latest_session_for_peer(source='telegram', session_key='missing', user_id='',
        chat_id='c', chat_type='private', thread_id='') is None
    # Exact-key lookup intentionally ignores a reset on another session_key.
    assert cp.routing.latest_session_for_peer(source='telegram', session_key='route').session.session_id == 'first'


def test_invalid_nullable_and_nonnullable_wire_rejected(cp):
    cp.snapshot['authority']['routing'] = [row('gateway_routing', scope='a', session_key='r', entry_json=None)]
    with pytest.raises(PermanentStoreError):
        cp.routing.load_routing_entries()
    assert cp.replaces == 0
