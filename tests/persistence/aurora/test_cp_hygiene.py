"""Whole hygiene/lease/handoff facet, real HTTP and disposable SQL oracle."""
from __future__ import annotations

import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from persistence.authority.coordination import HandoffStatus, TURN_LEASE_SWEEP_GRACE_SECONDS
from tests.persistence.aurora.legacy import _worker_graph as sql_oracle
from tests.persistence.aurora.legacy._coordination import AuroraCoordination, _ensure_hygiene_table
from persistence.aurora.coordination_cp.hygiene import CPHygiene
from persistence.aurora.coordination_cp.profile_graph import EXTRA_TABLES, PROFILE_DOMAINS, ProfileTransaction
from persistence.aurora.coordination_cp.transaction import CoordinationClient, Owner
from persistence.core.errors import AuthorityRefusal, PersistenceError
from persistence.authority.metadata_keys import POLICY_PREFIX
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
    monkeypatch.setattr('tests.persistence.aurora.legacy._coordination.holder_process_is_dead', lambda h: h in owned_graph.dead)
    return owned_graph


def result(call):
    try:
        return 'ok', call()
    except AuthorityRefusal as exc:
        return type(exc).__name__, exc.reason


def legacy(snapshot, method, *args, **kwargs):
    # Only this disposable test oracle creates an SQL database. The CP caller
    # remains under sqlite3.connect veto (including :memory:) throughout.
    with _SQLITE_CONNECT(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        sql_oracle._setup(conn)
        sql_oracle._hydrate(conn, snapshot)
        _ensure_hygiene_table(conn)
        conn.executemany('INSERT INTO gateway_hygiene_state VALUES(?, ?)',
                         [(r['session_key'], r['failure_streak']) for r in snapshot['hygiene']['entries']])
        local = SimpleNamespace(store_adapter=lambda: None, ensure_open=lambda: None,
            write=lambda fn, **kw: fn(conn), read=lambda fn, **kw: fn(conn))
        repo = AuroraCoordination(local)
        value = result(lambda: getattr(repo, method)(*args, **kwargs))
        changed = {**copy.deepcopy(snapshot), **sql_oracle._extract(conn)}
        changed['hygiene']['entries'] = [dict(r) for r in conn.execute('SELECT * FROM gateway_hygiene_state ORDER BY rowid')]
        return value, changed


def both(cp, method, *args, **kwargs):
    before = copy.deepcopy(cp.snapshot)
    expected, changed = legacy(before, method, *args, **kwargs)
    actual = result(lambda: getattr(cp.hygiene, method)(*args, **kwargs))
    assert actual == expected, (method, actual, expected)
    assert {k: v for k, v in cp.snapshot.items() if k != 'revisions'} == {k: v for k, v in changed.items() if k != 'revisions'}, method
    return actual[1]


def test_hygiene_and_handoff_complete_public_lifecycle(cp):
    assert both(cp, 'increment_hygiene_failure_streak', session_key='key') == 1
    assert both(cp, 'increment_hygiene_failure_streak', session_key='key') == 2
    both(cp, 'reset_hygiene_failure_streak', session_key='key')
    assert both(cp, 'increment_hygiene_failure_streak', session_key='') == 1
    both(cp, 'reset_hygiene_failure_streak', session_key='')
    assert not both(cp, 'has_pending_handoffs')
    assert both(cp, 'request_handoff', session_id='s', platform='p', require_settled=True)
    assert not both(cp, 'request_handoff', session_id='s', platform='other')
    assert both(cp, 'get_handoff', session_id='s').state == HandoffStatus.PENDING
    assert len(both(cp, 'list_pending_handoffs')) == 1
    assert both(cp, 'has_pending_handoffs')
    assert both(cp, 'claim_handoff', session_id='s')
    assert not both(cp, 'claim_handoff', session_id='s')
    assert not both(cp, 'fail_handoff', session_id='s', error='x', only_states=(HandoffStatus.PENDING,))
    assert both(cp, 'reclaim_stale_running_handoffs', error='x'*600) == ('s',)
    both(cp, 'complete_handoff', session_id='s')
    both(cp, 'complete_handoff', session_id='new')
    assert both(cp, 'request_handoff', session_id='s', platform='second')
    assert both(cp, 'fail_handoff', session_id='s', error='x'*600, only_states=())
    assert not both(cp, 'fail_handoff', session_id='missing', error='x')
    assert both(cp, 'get_handoff', session_id='missing') is None
    assert not both(cp, 'request_handoff', session_id='', platform='p')


@pytest.mark.parametrize('compression', [True, False])
@pytest.mark.parametrize('expires', [41.0, 42.0, 43.0])
@pytest.mark.parametrize('dead', [True, False])
@pytest.mark.parametrize('holder', ['old', 'new'])
def test_exact_lease_expiry_holder_liveness_and_no_renewal(cp, compression, expires, dead, holder):
    table, key = ('compression_locks', 'session_id') if compression else ('turn_leases', 'conversation_id')
    cp.snapshot['workers'][table] = [{key: 's', 'holder': 'old', 'acquired_at': 1.0, 'expires_at': expires}]
    if dead:
        cp.dead.add('old')
    suffix = 'compression_lock' if compression else 'turn_lease'
    both(cp, 'try_acquire_'+suffix, session_id='s', holder=holder, ttl_seconds=100.0)
    both(cp, 'refresh_'+suffix, session_id='s', holder=holder, ttl_seconds=20.0)
    if compression:
        both(cp, 'get_compression_lock_holder', session_id='s')
    else:
        both(cp, 'turn_lease_expires_at', session_id='s', holder=holder)
    both(cp, 'release_'+suffix, session_id='s', holder='foreign')
    both(cp, 'release_'+suffix, session_id='s', holder=holder)


@pytest.mark.parametrize('binding', [True, False])
def test_turn_key_lineage_sweep_and_ttl_clamping(cp, binding):
    if binding:
        cp.snapshot['authority']['targets'] = [profile.row('binding_targets', session_id='child', owner_id='root')]
    else:
        cp.snapshot['authority']['receipts'] = [dict(key=POLICY_PREFIX+'root', value=json.dumps({'lineage': ['root', 'child']}))]
    cp.snapshot['workers']['turn_leases'] = [dict(conversation_id='old', holder='h', acquired_at=0.0,
                                               expires_at=42.0-TURN_LEASE_SWEEP_GRACE_SECONDS-1)]
    assert both(cp, 'try_acquire_turn_lease', session_id='child', holder='h', ttl_seconds=-10)
    assert cp.snapshot['workers']['turn_leases'] == [dict(conversation_id='root', holder='h', acquired_at=42.0, expires_at=42.1)]
    assert both(cp, 'turn_lease_expires_at', session_id='child', holder='h') == 42.1
    both(cp, 'release_turn_lease', session_id='child', holder='h')


@pytest.mark.parametrize('kind', ['worker', 'turn', 'compression'])
@pytest.mark.parametrize('status', ['live', 'dead', 'expired', 'boundary', 'unknown'])
def test_settled_atomic_handoff_gates(cp, kind, status):
    cp.snapshot['authority']['targets'] = [profile.row('binding_targets', session_id='child', owner_id='root')]
    if kind == 'worker':
        cp.snapshot['workers']['executions'] = [helpers.execution(sid='root', status='unknown' if status == 'unknown' else 'terminal' if status in ('dead', 'expired') else 'running')]
    else:
        table, key = ('compression_locks', 'session_id') if kind == 'compression' else ('turn_leases', 'conversation_id')
        cp.snapshot['workers'][table] = [{key: 'root', 'holder': 'h', 'acquired_at': 1.0,
                                         'expires_at': 41.0 if status == 'expired' else 42.0 if status == 'boundary' else 43.0}]
        if status == 'dead':
            cp.dead.add('h')
    before = copy.deepcopy(cp.snapshot)
    both(cp, 'request_handoff', session_id='child', platform='p', require_settled=True)
    both(cp, 'check_handoff_settled', session_id='child')
    if cp.snapshot['workers']['handoffs'] == []:
        assert cp.snapshot == before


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


def test_handoff_error_truncation_order_and_original_started_at(cp):
    cp.snapshot['workers']['handoffs'] = [profile.row('session_handoffs', session_id=sid,
        handoff_state='pending', started_at=at, handoff_platform=None, title=title)
        for sid, at, title in [('z', 3.0, 'ztitle'), ('a', 1.0, None), ('b', 1.0, 'btitle')]]
    assert [r.session_id for r in both(cp, 'list_pending_handoffs')] == ['a', 'b', 'z']
    both(cp, 'complete_handoff', session_id='z')
    both(cp, 'request_handoff', session_id='z', platform='new')
    assert cp.snapshot['workers']['handoffs'][0]['started_at'] == 3.0
    both(cp, 'fail_handoff', session_id='z', error='x'*600)
    assert len(cp.hygiene.get_handoff(session_id='z').error) == 500


def test_physical_owner_context_keeps_turn_leases_on_profile_graph(cp, control_plane, monkeypatch):
    from persistence.aurora._base import Context
    from persistence.aurora.coordination_cp import hygiene as hygiene_mod
    from persistence.aurora.coordination_cp.transcript_edit import Edit
    from persistence.aurora.coordination_cp.transcript_rows import guards, turn_key as transcript_turn_key
    from persistence.aurora.coordination_cp.transaction import Owner
    from persistence.aurora.coordination_cp.transport import PhysicalTransport
    from persistence.core.errors import TurnLeaseLost
    from tests.persistence.aurora.test_session_records_physical import row

    sessions = {}

    class FakeSessionRecords:
        def __init__(self, ctx, sid):
            assert ctx.coordination_owner is owner
            self.rows = sessions

    monkeypatch.setattr('persistence.aurora.coordination_cp.typed_legacy_runtime.observe', lambda ctx, sid: None)
    monkeypatch.setattr('persistence.aurora.coordination_cp.session_records.SessionRecords', FakeSessionRecords)
    owner = Owner('a' * 32, str(control_plane.scope.profile_dir))
    transport = PhysicalTransport(cp.transaction.client.transport, owner)
    ctx = Context(transport, control_plane.scope, read_only=False, coordination_owner=owner)
    hygiene = CPHygiene(cp.transaction, ctx)

    # 1. Pre-creation (absent from SessionRecords): falls back to ProfileSnapshot key.
    assert hygiene.try_acquire_turn_lease(session_id='s', holder='h', ttl_seconds=10)
    assert ctx.turn_leases.get_pending('s') is None
    assert ctx.sync_pending_turn_lease('s') is False
    assert hygiene.refresh_turn_lease(session_id='s', holder='h', ttl_seconds=20)
    assert hygiene.turn_lease_expires_at(session_id='s', holder='h') == 62.0
    hygiene.release_turn_lease(session_id='s', holder='h')
    assert cp.snapshot['workers']['turn_leases'] == []

    # 2. Reset child with authority target pointing at s_root: keys on s_child (matching transcript_rows.turn_key).
    cp.snapshot['authority']['targets'] = [
        profile.row('binding_targets', session_id='s_child', owner_id='s_root'),
    ]
    sessions['s_root'] = row('s_root', 1, end_reason='session_reset', ended_at=10.0)
    sessions['s_child'] = row('s_child', 2, parent_session_id='s_root', model_config='{"_reset_from":"s_root"}')
    from persistence.aurora.coordination_cp.profile_graph import ProfileSnapshot
    decoded_snap = ProfileSnapshot.decode({k: v for k, v in cp.snapshot.items() if k != 'revisions'})
    assert hygiene_mod.turn_key(decoded_snap, 's_child') == 's_root'
    assert hygiene.try_acquire_turn_lease(session_id='s_child', holder='h_reset', ttl_seconds=30)
    edit_reset = Edit(sessions, [], 0, cp.snapshot['workers'], None, 50.0, frozenset())
    assert transcript_turn_key(edit_reset, 's_child') == 's_child'
    guards(edit_reset, 's_child', holder='h_reset', ttl=30.0)
    hygiene.release_turn_lease(session_id='s_child', holder='h_reset')
    assert cp.snapshot['workers']['turn_leases'] == []

    # 3. Compression continuation without local target: keys on s_root (matching transcript_rows.turn_key),
    # and expired/dead pre-cutover native_lease is cleared while live foreign native_lease refuses.
    cp.snapshot['authority']['targets'] = []
    sessions.clear()
    sessions['s_root'] = row('s_root', 1, end_reason='compression', ended_at=10.0)
    sessions['s_comp'] = row('s_comp', 2, parent_session_id='s_root')
    assert hygiene.try_acquire_turn_lease(session_id='s_comp', holder='h_new', ttl_seconds=30)
    assert cp.snapshot['workers']['turn_leases'][0]['conversation_id'] == 's_root'

    stale_native = dict(session_id='s_comp', conversation_id='s_root', holder='h_old', acquired_at=1.0, expires_at=40.0)
    edit_expired = Edit(sessions, [], 0, cp.snapshot['workers'], dict(stale_native), 50.0, frozenset())
    guards(edit_expired, 's_comp', holder='h_new', ttl=30.0)
    assert edit_expired.native_lease is None

    live_native = dict(session_id='s_comp', conversation_id='s_root', holder='h_old', acquired_at=1.0, expires_at=90.0)
    edit_live = Edit(sessions, [], 0, cp.snapshot['workers'], dict(live_native), 50.0, frozenset())
    with pytest.raises(TurnLeaseLost):
        guards(edit_live, 's_comp', holder='h_new', ttl=30.0)

def test_physical_session_key_handles_typed_legacy_sessions_and_compression_chains(monkeypatch):
    from persistence.aurora.coordination_cp import hygiene as hygiene_mod
    from persistence.aurora.coordination_cp.typed_legacy_runtime import TypedLegacySession
    from persistence.core.identity import SessionId

    def make_rec(sid, *, parent=None, end_reason=None, model_config=None, source='desktop'):
        return SimpleNamespace(
            session_id=SessionId(sid),
            source=source,
            parent_session_id=SessionId(parent) if parent else None,
            end_reason=end_reason,
            model_config=model_config,
        )

    legacy_map = {
        'legacy-single': TypedLegacySession(make_rec('legacy-single')),
        'legacy-root': TypedLegacySession(make_rec('legacy-root', end_reason='compression')),
        'legacy-comp': TypedLegacySession(make_rec('legacy-comp', parent='legacy-root')),
        'legacy-fork': TypedLegacySession(make_rec(
            'legacy-fork', parent='legacy-root', model_config={'_reset_from': 'legacy-root'},
        )),
        'legacy-orphan': TypedLegacySession(make_rec('legacy-orphan', parent='missing-parent')),
    }
    calls = []

    def fake_observe(ctx, sid):
        calls.append(sid)
        if sid in ('large-exact', 'missing-parent'):
            raise AuthorityRefusal('storage_unavailable')
        return legacy_map.get(sid)

    class FakeSessionRecords:
        def __init__(self, ctx, sid):
            self.rows = {
                'large-exact': {'id': 'large-exact', 'parent_session_id': None, 'end_reason': None, 'model_config': None, 'source': 'desktop'},
            }

    monkeypatch.setattr('persistence.aurora.coordination_cp.typed_legacy_runtime.observe', fake_observe)
    monkeypatch.setattr('persistence.aurora.coordination_cp.session_records.SessionRecords', FakeSessionRecords)
    ctx = SimpleNamespace()

    assert hygiene_mod._physical_session_key(ctx, 'legacy-single') == 'legacy-single'
    assert hygiene_mod._physical_session_key(ctx, 'legacy-comp') == 'legacy-root'
    assert hygiene_mod._physical_session_key(ctx, 'legacy-fork') == 'legacy-fork'
    assert hygiene_mod._physical_session_key(ctx, 'large-exact') == 'large-exact'
    assert hygiene_mod._physical_session_key(ctx, 'legacy-orphan') == 'legacy-orphan'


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
