"""Whole public binding contract: real HTTP, SQL veto and CP-native assertions."""
from __future__ import annotations

import copy
import sqlite3

import pytest

from persistence.authority.admissions import GateRefusal
from persistence.authority.bindings import NewApiBinding, NewSessionBinding, SessionBindingRepository, local_session_id
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.core.errors import AuthorityRefusal, PersistenceError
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
    monkeypatch.setattr('persistence.aurora.coordination_cp.bindings.time.time', lambda: 42.0)
    return owned_graph


def outcome(call):
    try:
        return 'ok', call()
    except AuthorityRefusal as exc:
        return type(exc).__name__, exc.reason
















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



