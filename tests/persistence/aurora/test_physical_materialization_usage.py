"""Public creation/accounting use the landed physical wire, never label APIs."""
from __future__ import annotations

import copy
import sqlite3

import pytest

from persistence import ProfileScope
from persistence.aurora import AuroraBackend
from persistence.aurora.coordination_cp.session_records import _KEYS
from persistence.aurora.coordination_cp.usage import COLUMNS, UsageCut
from persistence.conversation.sessions import NewSession
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable
from persistence.core.identity import SessionId


def cell(value):
    if value is None:
        return ['null', None]
    if type(value) is int:
        return ['integer', str(value)]
    if type(value) is float:
        return ['real', value.hex()]
    return ['text', value]


def source(sid='canonical-session'):
    row = dict.fromkeys(_KEYS)
    row.update(id=sid, source_row_order=1, source='cli', profile_name='default')
    return {'record': {key: cell(value) for key, value in row.items()}, 'state_version': 7}


class Wire:
    base_url = 'http://127.0.0.1:4'

    def __init__(self):
        self.calls = []
        self.value = {'sessions': [source()], 'session_model_usage': []}
        self.epoch = 3
        self.error = None
        self.reply = None

    def request(self, method, path, *, body=None, query=None, **kwargs):
        self.calls.append((method, path, copy.deepcopy(body), copy.deepcopy(query)))
        if path.endswith('/latest'):
            return {'epoch': self.epoch, 'revision': 9, 'instance_id': 'fixture'}
        if path.endswith('/usage/read'):
            return copy.deepcopy(self.value)
        if self.error:
            raise self.error
        if self.reply is not None:
            return self.reply
        if method == 'PUT':
            return {'session': {'id': 'canonical-session', 'state_version': 1}}
        if path.endswith('/usage'):
            return {'session_id': 'canonical-session', 'state_version': 8}
        if path == '/v1/usage/totals':
            return {'tokens': 123, 'cost_usd': 0.0}
        pytest.fail('Unexpected path '+path)

    def close(self):
        pass


@pytest.fixture
def opened(tmp_path, monkeypatch, physical_owner_enabled):
    (tmp_path/'install_id').write_text('a'*32+'\n')
    def veto(*args, **kwargs):
        pytest.fail('Runtime SQLite '+str(args))
    monkeypatch.setattr(sqlite3, 'connect', veto)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', veto)
    wire = Wire()
    backend = AuroraBackend(transport=wire)
    store = backend.open(ProfileScope(tmp_path, 'default'))
    try:
        yield store, wire
    finally:
        backend.close()


@pytest.mark.parametrize('profile', ['default', 'coder'])
@pytest.mark.parametrize('failure', [None, 'stale_epoch', 'owner_mismatch'])
def test_physical_readers_create_with_physical_authority(tmp_path, monkeypatch, profile, failure):
    root = tmp_path / 'home'
    home = root if profile == 'default' else root / 'profiles' / profile
    home.mkdir(parents=True)
    (root / 'install_id').write_text('a' * 32 + '\n')
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '1')
    wire = Wire()
    if failure == 'stale_epoch':
        wire.epoch = None
    if failure == 'owner_mismatch':
        wire.error = AuthorityRefusal('owner_mismatch')
    backend = AuroraBackend(transport=wire)
    try:
        store = backend.open(ProfileScope(home, profile))
        sid = SessionId('canonical-session')
        spec = NewSession(session_id=sid, source='desktop', profile_name=profile)
        if failure:
            with pytest.raises(AuthorityRefusal, match=failure):
                store.sessions.create(spec)
        else:
            assert store.sessions.create(spec) == sid
        assert store.sessions._ctx.coordination_owner == store._owner
        assert store.messages._ctx.coordination_owner == store._owner
        assert store._physical_readers
        assert [method for method, _, _, _ in wire.calls] == (
            ['POST'] if failure == 'stale_epoch' else ['POST', 'PUT'])
        if failure != 'stale_epoch':
            body = wire.calls[-1][2]
            assert body['physical_owner'] == {
                'install_id': 'a' * 32, 'profile_home': str(home), 'epoch': 3}
            assert body['profile_name'] == profile
    finally:
        backend.close()


@pytest.mark.parametrize('profile', ['default', 'coder'])
@pytest.mark.parametrize('refused', [False, True])
def test_off_creation_uses_only_typed_session_routes(tmp_path, monkeypatch, profile, refused):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    home = tmp_path if profile == 'default' else tmp_path / 'profiles' / profile
    wire = Wire()
    original = wire.request

    def request(method, path, **kwargs):
        if method == 'GET' and path == '/v1/sessions/canonical-session':
            wire.calls.append((method, path, None, kwargs.get('query')))
            if refused:
                raise AuthorityRefusal('owner_mismatch')
            return None
        return original(method, path, **kwargs)

    wire.request = request
    backend = AuroraBackend(transport=wire)
    try:
        store = backend.open(ProfileScope(home, profile))
        spec = NewSession(session_id=SessionId('canonical-session'), source='desktop', profile_name=profile)
        if refused:
            with pytest.raises(AuthorityRefusal, match='owner_mismatch'):
                store.sessions.create(spec)
        else:
            assert store.sessions.create(spec) == spec.session_id
            assert wire.calls[-1][2]['profile_name'] == profile
            assert 'physical_owner' not in wire.calls[-1][2]
        assert [method for method, _, _, _ in wire.calls] == (['GET'] if refused else ['GET', 'PUT'])
        assert all(path == '/v1/sessions/canonical-session' for _, path, _, _ in wire.calls)
        assert store.sessions._ctx.coordination_owner is None
    finally:
        backend.close()


def test_public_create_uses_owned_put_without_unowned_get(opened):
    store, wire = opened
    sid = SessionId('canonical-session')
    assert store.sessions.create(NewSession(session_id=sid, source='cli', system_prompt='inline')) == sid
    assert [method for method, _, _, _ in wire.calls] == ['POST', 'PUT']
    body = wire.calls[-1][2]
    assert body['physical_owner'] == {'install_id': 'a'*32, 'profile_home': str(store.scope.profile_dir), 'epoch': 3}
    assert body['metadata']['system_prompt'] == 'inline'
    assert body['profile_name'] == 'default'


def test_public_create_retries_response_read_timeout_without_new_epoch(opened, monkeypatch):
    store, wire = opened
    original = wire.request
    puts = []

    def request(method, path, **kwargs):
        if method == 'PUT':
            puts.append((path, copy.deepcopy(kwargs)))
            if len(puts) == 1:
                raise TimeoutError('committed, response read timed out')
        return original(method, path, **kwargs)

    monkeypatch.setattr(wire, 'request', request)
    sid = SessionId('canonical-session')
    assert store.sessions.create(NewSession(session_id=sid, source='cli')) == sid
    assert len(puts) == 2 and puts[0] == puts[1]
    assert len([c for c in wire.calls if c[1].endswith('/latest')]) == 1


@pytest.mark.parametrize('operation', ['create', 'usage'])
def test_absent_epoch_never_allocates(opened, operation):
    store, wire = opened
    wire.epoch = None
    if operation == 'create':
        with pytest.raises(AuthorityRefusal, match='stale_epoch'):
            store.sessions.create(NewSession(session_id=SessionId('canonical-session'), source='cli'))
    else:
        store.usage.queue_usage(SessionId('canonical-session'), UsageDelta(tokens=TokenCounts(input_tokens=3)))
        assert not store.usage.flush_usage()
    assert len(wire.calls) == 1
    assert wire.calls[0][1].endswith('/latest')


def test_public_usage_single_cas_carries_real_task_route_and_provenance(opened):
    store, wire = opened
    store.usage.queue_usage(SessionId('canonical-session'), UsageDelta(tokens=TokenCounts(input_tokens=3),
        route=BillingRoute(model='actual-model', billing_provider='p', billing_base_url='u', billing_mode='subscription'),
        task='voice', api_call_count=2, cost_status='known', cost_source='provider', pricing_version='v1', prompt_cache_clock='clock'))
    assert len(wire.calls) == 3
    body = wire.calls[-1][2]
    assert body['expected_state_version'] == 7 and body['physical_owner']['epoch'] == 3
    assert body['task'] == 'voice' and body['model'] == 'actual-model'
    assert body['cost_status'] == 'known' and body['prompt_cache_clock'] == 'clock'
    assert body['billing_mode'] == 'subscription' and body['api_call_count'] == 2
    assert not any(method == 'PATCH' for method, _, _, _ in wire.calls)


@pytest.mark.parametrize('error', [StoreUnavailable('unknown'), AuthorityRefusal('revision_conflict')])
def test_usage_refusal_or_unknown_never_replays_or_claims_flush(opened, error):
    store, wire = opened
    wire.error = error
    store.usage.queue_usage(SessionId('canonical-session'), UsageDelta(tokens=TokenCounts(input_tokens=3)))
    assert not store.usage.flush_usage()
    assert not store.usage.flush_usage()
    assert len(wire.calls) == 3  # one source cut, one epoch observation, one POST
    assert sum(path.endswith('/usage') for _, path, _, _ in wire.calls) == 1


@pytest.mark.parametrize('reply', [{}, {'session_id':'other', 'state_version':8}, {'session_id':'canonical-session','state_version':9}])
def test_bad_usage_ack_is_unknown_not_replayed(opened, reply):
    store, wire = opened
    wire.reply = reply
    store.usage.queue_usage(SessionId('canonical-session'), UsageDelta(tokens=TokenCounts(input_tokens=3)))
    assert not store.usage.flush_usage()
    assert len(wire.calls) == 3


def test_auxiliary_is_one_attribution_only_write(opened):
    store, wire = opened
    store.usage.record_auxiliary_usage(SessionId('canonical-session'), 'speech', model='aux', tokens=TokenCounts(output_tokens=4))
    body = wire.calls[-1][2]
    assert body['auxiliary'] is True and body['task'] == 'speech'
    assert body['model'] == 'aux' and body['output_tokens'] == 4 and body['api_call_count'] == 1
    assert 'actual_cost_usd' not in body


def test_totals_qualified_both_dimensions_and_known_zero(opened):
    store, wire = opened
    totals = store.usage.usage_totals()
    assert totals.tokens == 123 and totals.cost_usd == 0.0
    assert wire.calls[0][3]['install_id'] == 'a'*32
    assert wire.calls[0][3]['profile_home'] == str(store.scope.profile_dir)
    assert len(wire.calls) == 1  # no epoch allocation or observation


@pytest.mark.parametrize('damage', ['duplicate_session', 'duplicate_order', 'missing_record', 'foreign_ledger', 'duplicate_ledger'])
def test_invalid_cut_refuses_instead_of_partial_or_projection(opened, damage):
    store, wire = opened
    if damage == 'duplicate_session':
        wire.value['sessions'].append(source())
    elif damage == 'duplicate_order':
        wire.value['sessions'].append(source('other'))
    elif damage == 'missing_record':
        del wire.value['sessions'][0]['record']['title']
    else:
        row = dict.fromkeys(COLUMNS, 0)
        row.update(session_id='foreign' if damage == 'foreign_ledger' else 'canonical-session',
            model='m', billing_provider='p', billing_base_url='u', billing_mode='', task='')
        entry = {'source_row_order':1, 'record':{k:cell(v) for k,v in row.items()}}
        wire.value['session_model_usage'] = [entry] * (2 if damage == 'duplicate_ledger' else 1)
    with pytest.raises(PermanentStoreError):
        UsageCut(store.usage._ctx)
    assert len(wire.calls) == 1

def ledger_entry(order, *, model='m', task='', url='url', calls=1, last=10.):
    row = dict.fromkeys(COLUMNS, 0)
    row.update(session_id='canonical-session', model=model, billing_provider='p', billing_base_url=url,
        billing_mode='subscription', task=task, api_call_count=calls, first_seen=1., last_seen=last,
        estimated_cost_usd=.5, actual_cost_usd=0., cost_status=None, cost_source=None)
    return dict(source_row_order=order, record={key:cell(value) for key,value in row.items()})


def test_recent_route_uses_true_ledger_and_source_order_not_session_totals(opened):
    store, wire = opened
    wire.value['session_model_usage'] = [ledger_entry(1,model='retired',calls=1000),
        ledger_entry(2,model='current',calls=1),ledger_entry(3,model='aux',task='speech',last=99.)]
    route = store.usage.recent_route(SessionId('canonical-session'))
    assert route.route.model == 'current' and route.api_call_count == 1
    assert len(wire.calls)==1 and wire.calls[0][2].keys()=={'install_id','profile_home'}
    rows=store.usage.original_model_usage()
    assert [row['model'] for row in rows]==['retired','current','aux']
    rows[0]['model']='mutated'
    assert store.usage.original_model_usage()[0]['model']=='retired'


def test_task_and_route_dimensions_are_not_deduped(opened):
    store, wire = opened
    wire.value['session_model_usage']=[ledger_entry(1,task='speech',url='u1'),ledger_entry(2,task='speech',url='u2')]
    for entry in wire.value['session_model_usage']:
        entry['record']['input_tokens']=cell(7)
    assert len(store.usage.original_model_usage())==2
    usage=store.usage.auxiliary_usage_by_task(SessionId('canonical-session'))
    assert usage['speech'].tokens.input_tokens==14 and usage['speech'].api_call_count==2
    assert usage['speech'].estimated_cost_usd==1.


def test_readonly_usage_refuses_before_any_http(tmp_path):
    (tmp_path/'install_id').write_text('a'*32+'\n')
    wire=Wire()
    backend=AuroraBackend(transport=wire,read_only=True)
    try:
        store=backend.open(ProfileScope(tmp_path,'default'))
        with pytest.raises(PermanentStoreError):
            store.usage.queue_usage(SessionId('canonical-session'),UsageDelta())
        with pytest.raises(PermanentStoreError):
            store.usage.record_auxiliary_usage(SessionId('canonical-session'),'speech')
        assert wire.calls==[]
    finally:
        backend.close()

pytestmark = pytest.mark.usefixtures("physical_owner_enabled")
