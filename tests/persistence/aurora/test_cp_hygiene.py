"""Whole hygiene/lease/handoff facet, real HTTP and disposable SQL oracle."""
from __future__ import annotations

import sqlite3

import pytest

from persistence.aurora.coordination_cp.hygiene import CPHygiene
from persistence.aurora.coordination_cp.profile_graph import EXTRA_TABLES, PROFILE_DOMAINS, ProfileTransaction
from persistence.aurora.coordination_cp.transaction import CoordinationClient, Owner
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE_CONNECT = sqlite3.connect
owned_graph = helpers.owned_graph
isolated_cp = pure.isolated_cp


@pytest.fixture
def cp(owned_graph, monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:4')
    state = helpers.empty()
    for domain in PROFILE_DOMAINS:
        state.setdefault(domain, {})
    for table in EXTRA_TABLES:
        state[table.domain][table.label] = []
    state['revisions'] = dict.fromkeys(PROFILE_DOMAINS, 0)
    owned_graph.snapshot = state
    owned_graph.transaction = ProfileTransaction(CoordinationClient(owned_graph.remote.transport, Owner('a'*32, '/fixture')), read_only=False)
    owned_graph.hygiene = CPHygiene(owned_graph.transaction)
    owned_graph.dead = set()
    monkeypatch.setattr('persistence.aurora.coordination_cp.hygiene.time.time', lambda: 42.0)
    monkeypatch.setattr('persistence.aurora.coordination_cp.hygiene.holder_process_is_dead', lambda h: h in owned_graph.dead)
    return owned_graph


def result(call):
    try:
        return 'ok', call()
    except AuthorityRefusal as exc:
        return type(exc).__name__, exc.reason














@pytest.mark.parametrize('domain', PROFILE_DOMAINS)
def test_cas_conflict_reobserves_new_holder_before_settled_publication(cp, monkeypatch, domain):
    probes = []
    monkeypatch.setattr('persistence.aurora.coordination_cp.hygiene.holder_process_is_dead', lambda h: probes.append(h) or False)
    def concurrent(state, body):
        if state.replaces == 1:
            state.snapshot['workers']['compression_locks'].append(dict(session_id='s', holder='new-live', acquired_at=42.0, expires_at=100.0))
            state.snapshot['revisions'][domain] += 1
    cp.before_replace = concurrent
    with pytest.raises(AuthorityRefusal, match='session_busy'):
        cp.hygiene.request_handoff(session_id='s', platform='p', require_settled=True)
    assert probes == ['new-live'] and cp.reads == 2 and cp.replaces == 1
    assert cp.snapshot['workers']['handoffs'] == []


@pytest.mark.parametrize('verb', [
    lambda r: r.try_acquire_compression_lock(session_id='s', holder='h'),
    lambda r: r.refresh_compression_lock(session_id='s', holder='h'),
    lambda r: r.release_compression_lock(session_id='s', holder='h'),
    lambda r: r.get_handoff(session_id='s'), lambda r: r.list_pending_handoffs(),
    lambda r: r.reclaim_stale_running_handoffs(error='x'),
    lambda r: r.try_acquire_turn_lease(session_id='s', holder='h'),
])
def test_cp_readiness_errors_propagate_not_empty_or_false(cp, verb):
    cp.read_reply = (409, {'detail': {'reason': 'domain_not_ready'}})
    with pytest.raises(PersistenceError):
        verb(cp.hygiene)
    assert cp.replaces == 0


@pytest.mark.parametrize('reply', [(0, b''), (503, {'detail': 'unknown'})])
def test_unknown_handoff_outcome_no_replay(cp, reply):
    cp.replace_reply = reply
    with pytest.raises(PersistenceError):
        cp.hygiene.request_handoff(session_id='s', platform='p')
    assert cp.replaces == cp.reads == 1
    assert len(cp.snapshot['workers']['handoffs']) == 1

@pytest.mark.parametrize('case', ['precreation', 'present', 'sync', 'pending-empty', 'error'])
def test_real_session_http_and_pending_cp_graph_contract(cp, control_plane, case):
    import os
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.aurora._base import Context
    from persistence.aurora._transport import AuroraTransport

    transport = AuroraTransport(client=ControlPlaneClient(os.environ['HERMES_CONTROL_PLANE_URL'], token='fixture'))
    ctx = Context(transport, control_plane.scope, read_only=False)
    hygiene = CPHygiene(cp.transaction, ctx)
    path = '/v1/sessions/s/turn-lease'
    keys = [('GET', path), ('POST', path), ('POST', path+'/refresh'), ('DELETE', path)]
    for key in keys:
        control_plane.errors[key] = (404, {'detail': 'session absent'})
    try:
        if case == 'error':
            control_plane.errors[('POST', path)] = (503, {'detail': 'unknown'})
            with pytest.raises(PersistenceError):
                hygiene.try_acquire_turn_lease(session_id='s', holder='h')
            assert cp.requests == [] and len(control_plane.calls) == 1
            assert ctx.turn_leases.get_pending('s') is None
            return
        if case == 'present':
            control_plane.errors.clear()
            control_plane.response_overrides.update({('POST', path): {'acquired': True},
                ('POST', path+'/refresh'): {'refreshed': True},
                ('GET', path): {'lease': dict(holder='h', expires_at=500.0)}, ('DELETE', path): {'released': True}})
            assert hygiene.try_acquire_turn_lease(session_id='s', holder='h')
            assert ctx.turn_leases.get_pending('s') is None and cp.requests == []
            assert hygiene.refresh_turn_lease(session_id='s', holder='h')
            assert hygiene.turn_lease_expires_at(session_id='s', holder='h') == 500.0
            assert hygiene.turn_lease_expires_at(session_id='s', holder='foreign') is None
            hygiene.release_turn_lease(session_id='s', holder='h')
            assert cp.snapshot['workers']['turn_leases'] == []
            return
        assert hygiene.try_acquire_turn_lease(session_id='s', holder='h', ttl_seconds=10)
        assert ctx.turn_leases.get_pending('s') == ('h', 10.0)
        assert hygiene.turn_lease_expires_at(session_id='s', holder='h') == 52.0
        if case == 'sync':
            control_plane.errors.pop(('POST', path))
            control_plane.response_overrides[('POST', path)] = {'acquired': True}
            assert hygiene.refresh_turn_lease(session_id='s', holder='h')
            assert ctx.turn_leases.get_pending('s') is None
        elif case == 'pending-empty':
            control_plane.errors.pop(('GET', path))
            control_plane.response_overrides[('GET', path)] = {'lease': None}
            assert hygiene.turn_lease_expires_at(session_id='s', holder='h') == 52.0
        else:
            assert hygiene.refresh_turn_lease(session_id='s', holder='h', ttl_seconds=20)
            assert hygiene.turn_lease_expires_at(session_id='s', holder='h') == 62.0
        hygiene.release_turn_lease(session_id='s', holder='h')
        assert ctx.turn_leases.get_pending('s') is None
        assert cp.snapshot['workers']['turn_leases'] == []
    finally:
        transport.close()


@pytest.mark.parametrize('read_only', [True, False])
def test_handle_closed_readonly_preserved(cp, read_only):
    if read_only:
        cp.transaction.read_only = True
    else:
        cp.transaction.close()
    with pytest.raises(PersistenceError):
        cp.hygiene.request_handoff(session_id='s', platform='p')
    assert cp.requests == []







def test_remote_ctx_rejects_physical_coordination_owner(cp, control_plane):
    from persistence.aurora._base import Context
    from persistence.aurora.coordination_cp.transaction import Owner
    from persistence.aurora.coordination_cp.transport import PhysicalTransport

    owner = Owner('a' * 32, str(control_plane.scope.profile_dir))
    owned_ctx = Context(
        PhysicalTransport(cp.transaction.client.transport, owner),
        control_plane.scope,
        read_only=False,
        coordination_owner=owner,
    )
    with pytest.raises(ValueError, match='remote_ctx must not carry a physical coordination_owner'):
        CPHygiene(cp.transaction, owned_ctx, remote_ctx=owned_ctx)
