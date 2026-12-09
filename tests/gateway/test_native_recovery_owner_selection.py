"""Native startup scans routed physical membership, not shared index lineage."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.run_runtime import recover_profile_native_sessions
from gateway.session import SessionEntry, SessionSource
from gateway.session_authorities import SessionAuthorities
from persistence.core.errors import AuthorityRefusal


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    root, secondary = tmp_path / 'root', tmp_path / 'root' / 'profiles' / 'secondary'
    secondary.mkdir(parents=True)
    (root / 'config.yaml').write_text('{}')
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.setattr('gateway.run._hermes_home', root)
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True, sessions_dir=root / 'sessions'))
    runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    calls = []
    authorities = {}
    for home, name in ((root, None), (secondary, 'secondary')):
        def owns(sid, home=home):
            calls.append(('owns', home, sid))
            if sid == 'foreign':
                raise AuthorityRefusal('owner_mismatch')
            return sid != 'absent'
        def logical(sid, home=home):
            calls.append(('lineage', home, sid))
            if sid in {'foreign', 'absent'} or sid.startswith('other'):
                raise AuthorityRefusal('owner_mismatch')
            return sid.replace('-tip', '')
        admissions = SimpleNamespace(pending_targets=lambda **kw: {'queued', 'unknown'},
            latest_admission=lambda **kw: None)
        store = SimpleNamespace(sessions=SimpleNamespace(owns_session=owns), admissions=admissions)
        authority = SimpleNamespace(runner=runner, profile_id=str(home), persistence=store, logical_owner=logical,
            recover_native_sessions=AsyncMock(return_value={'queued': 'scheduled', 'unknown': 'unknown_execution'}))
        runner.session_authorities.add(home, authority, name=name)
        authorities[home] = authority
    # Isolate dispatch from execution; pending detached sessions still reach their real seam.
    detached = []
    monkeypatch.setattr('gateway.session_detached.recover_detached_sessions',
                        lambda authority, pending: detached.append((authority, pending)) or [])
    monkeypatch.setattr(runner, '_resolve_profile_home_for_source',
                        lambda source: secondary if source.profile == 'secondary' else root)
    adapter = SimpleNamespace()
    monkeypatch.setattr(runner, '_adapter_for_source', lambda source: adapter)
    monkeypatch.setattr(runner, '_restored_source', lambda entry: entry.origin)
    now = datetime.now()
    entries = []
    for sid, profile in [('foreign', None), ('absent', None), ('other-secondary', 'secondary'),
                         ('queued-tip', None), ('unknown', None), ('queued', 'secondary')]:
        source = SessionSource(platform=Platform.TELEGRAM, chat_id=sid, user_id='42', profile=profile)
        entries.append(SessionEntry(f'agent:{profile or "main"}:telegram:dm:{sid}', sid, now, now, origin=source))
    runner.session_store._entries = {entry.session_key: entry for entry in entries}
    runner.session_store._loaded = True
    yield SimpleNamespace(runner=runner, root=root, secondary=secondary, authorities=authorities,
                          calls=calls, detached=detached, entries=entries, adapter=adapter)
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_native_recovery_verifies_only_its_routed_membership_before_lineage(recovery):
    r = recovery
    authority = r.authorities[r.root]
    out = await recover_profile_native_sessions(r.runner, authority)
    assert out == {'queued': 'scheduled', 'unknown': 'unknown_execution'}
    assert sorted(r.calls) == sorted([('owns', r.root, 'foreign'), ('owns', r.root, 'absent'),
                       ('owns', r.root, 'queued-tip'), ('lineage', r.root, 'queued-tip'),
                       ('owns', r.root, 'unknown'), ('lineage', r.root, 'unknown')])
    for sid in ('queued-tip', 'unknown'):
        assert r.calls.index(('owns', r.root, sid)) < r.calls.index(('lineage', r.root, sid))
    bindings = authority.recover_native_sessions.call_args.args[0]
    assert [(sid, source.chat_id, adapter) for sid, source, adapter in bindings] == [
        ('queued', 'queued-tip', r.adapter), ('unknown', 'unknown', r.adapter)]
    assert r.detached == [(authority, set())]
    assert len(r.runner.session_store.list_sessions()) == len(r.entries)


@pytest.mark.asyncio
async def test_secondary_recovery_never_probes_root_routes(recovery):
    r = recovery
    authority = r.authorities[r.secondary]
    # The other secondary row is an authentic routed member for this test.
    authority.logical_owner = lambda sid: r.calls.append(('lineage', r.secondary, sid)) or sid
    await recover_profile_native_sessions(r.runner, authority)
    assert sorted(r.calls) == sorted([
        ('owns', r.secondary, 'other-secondary'), ('lineage', r.secondary, 'other-secondary'),
        ('owns', r.secondary, 'queued'), ('lineage', r.secondary, 'queued')])
    for sid in ('other-secondary', 'queued'):
        assert r.calls.index(('owns', r.secondary, sid)) < r.calls.index(('lineage', r.secondary, sid))
    assert [sid for sid, _, _ in authority.recover_native_sessions.call_args.args[0]] == ['queued']


@pytest.mark.asyncio
async def test_empty_pending_reads_no_routes_membership_or_lineage(recovery, monkeypatch):
    authority = recovery.authorities[recovery.root]
    authority.persistence.admissions.pending_targets = lambda **kw: set()
    monkeypatch.setattr(recovery.runner.session_store, 'list_sessions',
                        lambda: pytest.fail('empty pending must not enumerate historical routes'))
    authority.recover_native_sessions.return_value = {}
    assert await recover_profile_native_sessions(recovery.runner, authority) == {}
    assert recovery.calls == []


@pytest.mark.asyncio
async def test_bare_origin_is_not_reinterpreted_as_the_scanning_secondary(recovery, monkeypatch):
    from gateway.session_authorities import owner_scope
    from hermes_constants import get_hermes_home
    r = recovery
    monkeypatch.setattr(r.runner, '_resolve_profile_home_for_source', lambda source: get_hermes_home())
    with owner_scope(r.authorities[r.secondary]):
        await recover_profile_native_sessions(r.runner, r.authorities[r.secondary])
    assert r.calls == []
    assert r.authorities[r.secondary].recover_native_sessions.call_args.args[0] == []


@pytest.mark.parametrize('sid', ['foreign', 'absent', 'queued-tip'])
def test_settled_relay_source_uses_the_same_membership_fence(recovery, monkeypatch, sid):
    from gateway.session_native_recovery_routes import verified_restored_relay_source
    r = recovery
    entry = next(e for e in r.entries if e.session_id == sid)
    authority = r.authorities[r.root]
    payload = {'native_text_v1': {'route': entry.session_key, 'provenance': {'relay': 'seal'}}}
    reads = []
    authority.persistence.admissions.latest_admission = lambda **kw: reads.append(kw) or SimpleNamespace(payload=payload)
    restored = object()
    monkeypatch.setattr('gateway.session_native_recovery_routes.restore_native_source', lambda *args: restored)
    result = verified_restored_relay_source(r.runner, entry)
    assert result is (restored if sid == 'queued-tip' else None)
    assert bool(reads) is (sid == 'queued-tip')
    assert all(home == r.root for _, home, _ in r.calls)


@pytest.mark.parametrize('stage,reason', [('scan', 'storage_unavailable'), ('membership', 'storage_unavailable'),
                                         ('lineage', 'owner_mismatch'), ('source', 'owner_mismatch')])
@pytest.mark.asyncio
async def test_owned_failures_abort_instead_of_false_empty_success(recovery, stage, reason):
    authority = recovery.authorities[recovery.root]
    def refuse(*args, **kwargs):
        raise AuthorityRefusal(reason)
    if stage == 'scan':
        authority.persistence.admissions.pending_targets = refuse
    elif stage == 'membership':
        authority.persistence.sessions.owns_session = refuse
    elif stage == 'lineage':
        authority.logical_owner = refuse
    else:
        authority.persistence.admissions.latest_admission = refuse
    with pytest.raises(AuthorityRefusal, match=reason):
        await recover_profile_native_sessions(recovery.runner, authority)
    authority.recover_native_sessions.assert_not_called()
    assert recovery.detached == []


def test_release_unknown_turn_markers_fences_foreign_and_absent_routes(recovery):
    from gateway.run_runtime import release_unknown_turn_markers

    r = recovery
    r.authorities[r.secondary].logical_owner = lambda sid: r.calls.append(('lineage', r.secondary, sid)) or sid
    for auth in r.authorities.values():
        auth.persistence.bindings = SimpleNamespace(lineage_owner=lambda sid: sid)
        auth.persistence.admissions.pending_targets = lambda **kw: {'unknown'}
    for entry in r.entries:
        entry.active_turn_token = f'tok-{entry.session_id}'
    cleared = []
    r.runner.session_store.clear_turn_active = lambda key, tok: cleared.append((key, tok))
    release_unknown_turn_markers(r.runner)
    assert cleared == [('agent:main:telegram:dm:unknown', 'tok-unknown')]
    assert ('lineage', r.root, 'foreign') not in r.calls
    assert ('lineage', r.root, 'absent') not in r.calls
    assert ('lineage', r.secondary, 'foreign') not in r.calls


def test_route_recovery_fences_foreign_shared_index_entry(recovery):
    from gateway.session_route_recovery import _names_another_conversation, _routed_entry

    r = recovery
    authority = r.authorities[r.root]
    foreign_entry = next(e for e in r.entries if e.session_id == 'foreign')
    assert _routed_entry(authority, 'queued', foreign_entry.session_key) is None
    assert _names_another_conversation(authority, 'queued', foreign_entry.session_key) is True
    assert ('lineage', r.root, 'foreign') not in r.calls


def test_restored_session_authority_avoids_disk_env_reparse_and_handles_none_source(recovery, monkeypatch):
    from gateway.run_restored_delivery import restored_session_authority

    r = recovery
    entry = next(e for e in r.entries if e.session_id == 'queued-tip')
    monkeypatch.setattr('agent.secret_scope.load_env_file',
                        lambda *a, **kw: pytest.fail('restored_session_authority must not read .env on disk'))
    assert restored_session_authority(r.runner, entry, None) is None
    assert restored_session_authority(r.runner, entry, entry.origin) is r.authorities[r.root]
