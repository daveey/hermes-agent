"""Public CP profile-identity proofs with sqlite3.connect veto including memory.

This explicitly injected repository does not assert complete primary assembly.
"""
from __future__ import annotations

import copy
import json

import pytest

from hermes_cli.control_plane import ControlPlaneClient
from persistence.aurora._transport import AuroraTransport
from persistence.aurora._worker_graph_rows import TABLES
from persistence.aurora.coordination_cp.profile_graph import EXTRA_TABLES, PROFILE_DOMAINS, ProfileSnapshot, ProfileTransaction
from persistence.aurora.coordination_cp.profile_identity import CPProfileIdentity
from persistence.aurora.coordination_cp.transaction import CoordinationClient, Owner
from persistence.core.errors import PermanentStoreError, PersistenceError
from persistence.housekeeping.profile_identity import ProfileIdentityCollision, ProfilePurgeCounts, ProfileRekeyCounts
from persistence.sqlite.conversation._store.local import API_BINDING_PREFIX, POLICY_PREFIX
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

isolated_cp = pure.isolated_cp
owned_graph = helpers.owned_graph


def row(sql, **values):
    table = next(table for table in (*TABLES, *EXTRA_TABLES) if table.sql == sql)
    result = {key: None if kind.endswith('?') else '' if kind == 's' else 0.0 if kind == 'f' else 0
              for key, kind in table.columns.items()}
    return result | values


def populated():
    state = helpers.empty()
    for domain in PROFILE_DOMAINS:
        state.setdefault(domain, {})
    for table in EXTRA_TABLES:
        state[table.domain][table.label] = []
    state['revisions'] = dict.fromkeys(PROFILE_DOMAINS, 0)
    state['metadata']['entries'] = [{'key': 'unchanged', 'value': 'literal "TEXT"'}]
    state['authority']['routing'] = [row('gateway_routing', scope='telegram', session_key='agent:old:route',
                                         entry_json=' {"session_key":"agent:old:route","origin":{"profile":"old"}} '),
                                     row('gateway_routing', scope='discord', session_key='agent:old:route', entry_json='bad JSON'),
                                     row('gateway_routing', scope='telegram', session_key='agent:old_extra:route', entry_json='[]')]
    payload = {'route': 'agent:old:route', 'profile_id': '/original/physical/home', 'lineage': ['root', 'head'],
               'entry': {'session_key': 'agent:old:route', 'session_id': 'head', 'origin': {'profile': 'old'}}}
    state['authority']['receipts'] = [{'key': prefix+'owner', 'value': json.dumps(payload)} for prefix in (API_BINDING_PREFIX, POLICY_PREFIX)]
    state['authority']['receipts'] += [{'key': API_BINDING_PREFIX+'malformed', 'value': 'not JSON'},
                                      {'key': 'foreign', 'value': json.dumps(payload)}, {'key': 'null', 'value': None}]
    state['authority']['targets'] = [row('binding_targets', session_id='target', owner_id='owner', source='api', route='agent:old:route')]
    state['authority']['peers'] = [row('routing_peers', session_id='s', source='telegram', profile_name='old',
                                      session_key='agent:old:route', origin_json=' {"profile":"old","other":1} '),
                                  row('routing_peers', session_id='other', source='telegram', profile_name='old_extra')]
    state['topics']['modes'] = [row('telegram_dm_topic_mode', profile_name='old', chat_id='c', user_id='u', enabled=1)]
    state['topics']['bindings'] = [row('telegram_dm_topic_bindings', profile_name='old', chat_id='c', thread_id='t',
                                       session_id='s', session_key='agent:old:route')]
    state['gateway']['heartbeats'] = [row('gateway_heartbeats', backend_id='b', profile='old', host='host', pid=123)]
    state['gateway']['obligations'] = [row('delivery_obligations', obligation_id=str(index), adapter_profile='old',
                                          session_key='agent:old:route', state=status, content='reply', updated_at=3.0)
                                      for index, status in enumerate(('pending', 'attempting', 'delivered', 'abandoned'))]
    state['hygiene']['entries'] = [row('gateway_hygiene_state', session_key='agent:old:route', failure_streak=2)]
    return state


@pytest.fixture
def cp(owned_graph, monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:4')
    owned_graph.snapshot = populated()
    client = CoordinationClient(owned_graph.remote.transport, Owner('a'*32, '/fixture'))
    owned_graph.transaction = ProfileTransaction(client, read_only=False)
    owned_graph.identity = CPProfileIdentity(owned_graph.transaction)
    return owned_graph


def test_real_transport_public_rekey_all_facets_no_sqlite(cp):
    before = copy.deepcopy(cp.snapshot)
    counts = cp.identity.rekey_profile(' old ', ' new\n')
    assert counts == ProfileRekeyCounts(
        gateway_heartbeats_profile=1, delivery_obligations_adapter_profile=4, delivery_obligations_session_key=4,
        telegram_dm_topic_mode_profile_name=1, telegram_dm_topic_bindings_profile_name=1,
        telegram_dm_topic_bindings_session_key=1, gateway_routing=2, api_binding_receipts=1, local_policy_receipts=1)
    actual = cp.snapshot
    assert actual['revisions'] == dict.fromkeys(PROFILE_DOMAINS, 1)
    assert actual['metadata'] == before['metadata']
    assert actual['ledger'] == before['ledger'] and actual['workers'] == before['workers']
    assert actual['hygiene'] == before['hygiene']
    assert [r['session_key'] for r in actual['authority']['routing']] == ['agent:new:route', 'agent:new:route', 'agent:old_extra:route']
    assert actual['authority']['routing'][1]['entry_json'] == 'bad JSON'
    entry = json.loads(actual['authority']['routing'][0]['entry_json'])
    assert entry == {'session_key': 'agent:new:route', 'origin': {'profile': 'new'}}
    assert actual['authority']['receipts'][2:] == before['authority']['receipts'][2:]
    for receipt in actual['authority']['receipts'][:2]:
        payload = json.loads(receipt['value'])
        assert payload['route'] == 'agent:new:route'
        assert payload['profile_id'] == '/original/physical/home'
        assert payload['lineage'] == ['root', 'head']
        assert payload['entry'] == {'session_key': 'agent:new:route', 'session_id': 'head', 'origin': {'profile': 'new'}}
    assert actual['authority']['targets'][0]['route'] == 'agent:new:route'
    assert actual['authority']['peers'][0]['profile_name'] == 'new'
    assert actual['authority']['peers'][0]['session_key'] == 'agent:new:route'
    assert json.loads(actual['authority']['peers'][0]['origin_json']) == {'profile': 'new', 'other': 1}
    assert actual['authority']['peers'][1] == before['authority']['peers'][1]
    assert actual['topics']['modes'][0]['profile_name'] == 'new'
    assert actual['topics']['bindings'][0]['session_key'] == 'agent:new:route'
    assert actual['gateway']['heartbeats'][0]['profile'] == 'new'
    assert all(r['adapter_profile'] == 'new' and r['session_key'] == 'agent:new:route' for r in actual['gateway']['obligations'])
    assert {p for p, _ in cp.requests} == {'/v1/coordination/profile-graph/read', '/v1/coordination/profile-graph/replace'}
    again = cp.identity.rekey_profile('old', 'new')
    assert set(again.as_dict()) == set(counts.as_dict()) and set(again.as_dict().values()) == {0}
    assert cp.identity.rekey_profile('new', 'old') == counts


@pytest.mark.parametrize('kind', ['routing', 'modes', 'bindings'])
def test_collision_before_any_publication_or_mutation(cp, kind):
    if kind == 'routing':
        cp.snapshot['authority']['routing'].append(row('gateway_routing', scope='telegram', session_key='agent:new:route', entry_json='{}'))
    else:
        cp.snapshot['topics'][kind].append({**cp.snapshot['topics'][kind][0], 'profile_name': 'new',
                                          **({'session_id': 'different'} if kind == 'bindings' else {})})
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(ProfileIdentityCollision):
        cp.identity.rekey_profile('old', 'new')
    assert cp.snapshot == before
    assert cp.reads == 1 and cp.replaces == 0


def test_routing_collision_is_scoped(cp):
    cp.snapshot['authority']['routing'].append(row('gateway_routing', scope='other', session_key='agent:new:route', entry_json='{}'))
    assert cp.identity.rekey_profile('old', 'new').gateway_routing == 2


def test_purge_terminal_history_preserved_and_idempotent(cp, monkeypatch):
    monkeypatch.setattr('persistence.aurora.coordination_cp.profile_identity.time.time', lambda: 42.0)
    before = copy.deepcopy(cp.snapshot)
    counts = cp.identity.purge_profile(' old ')
    assert counts == ProfilePurgeCounts(gateway_routing=2, gateway_heartbeats=1, delivery_obligations=2,
                                        telegram_dm_topic_mode=1, telegram_dm_topic_bindings=1)
    actual = cp.snapshot
    assert actual['authority']['routing'] == [before['authority']['routing'][2]]
    assert actual['authority']['peers'] == [before['authority']['peers'][1]]
    assert actual['topics'] == {'modes': [], 'bindings': []}
    assert actual['gateway']['heartbeats'] == []
    assert actual['gateway']['obligations'][2:] == before['gateway']['obligations'][2:]
    for original, changed in zip(before['gateway']['obligations'], actual['gateway']['obligations']):
        if original['state'] in ('pending', 'attempting'):
            assert changed == {**original, 'state': 'abandoned', 'updated_at': 42.0}
    for domain in ('metadata', 'ledger', 'workers', 'hygiene'):
        assert actual[domain] == before[domain]
    assert actual['authority']['receipts'] == before['authority']['receipts']
    assert actual['authority']['targets'] == before['authority']['targets']
    assert set(cp.identity.purge_profile('old').as_dict().values()) == {0}


@pytest.mark.parametrize('old,new', [('', 'new'), ('old', ''), ('old', 'old'), (' old ', 'old'), (None, 'new')])
def test_degenerate_rekey_does_not_touch_remote(cp, old, new):
    assert cp.identity.rekey_profile(old, new) == ProfileRekeyCounts()
    assert cp.requests == []


@pytest.mark.parametrize('name', ['', '  ', None])
def test_degenerate_purge_does_not_touch_remote(cp, name):
    assert cp.identity.purge_profile(name) == ProfilePurgeCounts()
    assert cp.requests == []


@pytest.mark.parametrize('domain', PROFILE_DOMAINS)
def test_conflict_each_clock_reduces_fresh_complete_cut(cp, domain):
    def compete(state, payload):
        if state.replaces == 1:
            state.snapshot['revisions'][domain] += 1
            state.snapshot['gateway']['heartbeats'].append(row('gateway_heartbeats', backend_id='concurrent', profile='old'))
    cp.before_replace = compete
    assert cp.identity.rekey_profile('old', 'new').gateway_heartbeats_profile == 2
    assert cp.reads == cp.replaces == 2
    assert cp.snapshot['revisions'] == {key: 2 if key == domain else 1 for key in PROFILE_DOMAINS}
    assert all(r['profile'] == 'new' for r in cp.snapshot['gateway']['heartbeats'])


@pytest.mark.parametrize('verb', ['rekey', 'purge'])
@pytest.mark.parametrize('status,payload', [(0, b''), (503, {'detail': 'uncertain'}),
                                          (409, {'detail': {'reason': 'storage_unavailable'}}), (200, {})])
def test_unknown_public_write_never_replayed_or_sqlite_fallback(cp, verb, status, payload):
    cp.replace_reply = status, payload
    with pytest.raises(PersistenceError):
        if verb == 'rekey':
            cp.identity.rekey_profile('old', 'new')
        else:
            cp.identity.purge_profile('old')
    assert cp.reads == cp.replaces == 1


@pytest.mark.parametrize('verb', ['rekey', 'purge'])
def test_readonly_public_operations_refuse_before_network(cp, verb):
    cp.transaction.read_only = True
    with pytest.raises(PermanentStoreError):
        if verb == 'rekey':
            cp.identity.rekey_profile('old', 'new')
        else:
            cp.identity.purge_profile('old')
    assert cp.requests == []


@pytest.mark.parametrize('domain', PROFILE_DOMAINS)
def test_readiness_never_inferred_from_other_domains(cp, domain):
    cp.read_reply = 409, {'detail': {'reason': 'storage_unavailable', 'detail': domain+' missing'}}
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(PersistenceError):
        cp.identity.purge_profile('old')
    assert cp.snapshot == before and cp.replaces == 0


def test_dead_cp_public_operation_touches_no_sqlite(tmp_path):
    client = ControlPlaneClient('http://127.0.0.1:4', token='isolated', timeout=0.1)
    transport = AuroraTransport(client=client)
    try:
        identity = CPProfileIdentity(ProfileTransaction(CoordinationClient(transport, Owner('a'*32, str(tmp_path))), read_only=False))
        before = set(tmp_path.iterdir())
        with pytest.raises(PersistenceError):
            identity.rekey_profile('old', 'new')
        assert set(tmp_path.iterdir()) == before
    finally:
        transport.close()


@pytest.mark.parametrize('domain,label,field,value', [
    ('topics', 'modes', 'enabled', True), ('topics', 'modes', 'enabled', 2**31),
    ('gateway', 'heartbeats', 'pid', True), ('gateway', 'heartbeats', 'host', '\u0000'),
    ('gateway', 'obligations', 'state', None), ('hygiene', 'entries', 'failure_streak', '1')])
def test_invalid_wire_rows_fail_before_reducer_or_publication(cp, domain, label, field, value):
    cp.snapshot[domain][label][0][field] = value
    with pytest.raises(PermanentStoreError):
        cp.identity.rekey_profile('old', 'new')
    assert cp.replaces == 0


def test_snapshot_wire_and_result_are_detached(cp):
    state = ProfileSnapshot.decode({d: cp.snapshot[d] for d in PROFILE_DOMAINS})
    state.gateway['heartbeats'][0]['profile'] = 'edited'
    assert cp.snapshot['gateway']['heartbeats'][0]['profile'] == 'old'
    wire = state.wire()
    wire['gateway']['heartbeats'].clear()
    assert len(state.gateway['heartbeats']) == 1
