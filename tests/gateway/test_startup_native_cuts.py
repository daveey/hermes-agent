"""Native recovery shares owner-fenced observations, never per-route whole-store cuts."""
import pytest
from types import SimpleNamespace

from tests.gateway import test_native_recovery_owner_selection as owner_fixtures

recovery = owner_fixtures.recovery


@pytest.mark.asyncio
async def test_native_recovery_batches_owned_lineages_after_routed_home_selection(recovery):
    from gateway.run_runtime import recover_profile_native_sessions
    r = recovery
    authority = r.authorities[r.root]
    batches = []
    r.entries[-1].session_id = 'unknown'  # same ID, different routed home must stay excluded

    def owned(ids):
        batches.append(tuple(ids))
        return {'queued-tip': ('queued', 'queued-tip'), 'unknown': ('unknown',)}

    authority.persistence.lineage = SimpleNamespace(owned_lineages=owned)
    authority.persistence.sessions.owns_session = lambda sid: pytest.fail('per-route membership scan')
    authority.logical_owner = lambda sid: pytest.fail('per-route lineage scan')
    await recover_profile_native_sessions(r.runner, authority)
    assert batches == [('foreign', 'absent', 'queued-tip', 'unknown')]
    bindings = authority.recover_native_sessions.call_args.args[0]
    assert [(sid, source.chat_id) for sid, source, _ in bindings] == [
        ('queued', 'queued-tip'), ('unknown', 'unknown')]
    assert r.detached == [(authority, set())]


@pytest.mark.asyncio
async def test_selected_routing_keeps_original_membership_and_identity_path(recovery):
    from gateway.run_runtime import recover_profile_native_sessions
    r = recovery
    authority = r.authorities[r.root]
    authority._selected_routing = SimpleNamespace(selected={'queued-tip'})
    authority.persistence.lineage = SimpleNamespace(owned_lineages=lambda ids: pytest.fail('selected store batch'))
    await recover_profile_native_sessions(r.runner, authority)
    assert ('owns', r.root, 'queued-tip') in r.calls
    assert ('lineage', r.root, 'queued-tip') in r.calls


@pytest.mark.asyncio
async def test_batch_failure_cannot_publish_native_bindings(recovery):
    from gateway.run_runtime import recover_profile_native_sessions
    from persistence.core.errors import StoreUnavailable
    r = recovery
    authority = r.authorities[r.root]

    def unavailable(ids):
        raise StoreUnavailable('read cut unavailable')

    authority.persistence.lineage = SimpleNamespace(owned_lineages=unavailable)
    with pytest.raises(StoreUnavailable):
        await recover_profile_native_sessions(r.runner, authority)
    authority.recover_native_sessions.assert_not_called()
    assert r.detached == []


@pytest.mark.asyncio
async def test_unknown_markers_use_the_batch_without_probing_other_homes(recovery, monkeypatch):
    from gateway import run_runtime
    r = recovery
    authority = r.authorities[r.root]
    monkeypatch.setattr(run_runtime, '_authorities', lambda runner: [authority])
    authority.persistence.admissions.pending_targets = lambda **kw: {'reset-owner'}
    authority.persistence.bindings = SimpleNamespace(
        lineage_owner=lambda sid: 'reset-owner' if sid == 'unknown' else sid)
    for entry in r.entries:
        entry.active_turn_token = 'fixture-token'
    batches, cleared = [], []

    def owned(ids):
        batches.append(tuple(ids))
        return {'queued-tip': ('queued', 'queued-tip'), 'unknown': ('unknown',)}

    authority.persistence.lineage = SimpleNamespace(owned_lineages=owned)
    authority.logical_owner = lambda sid: pytest.fail('scalar unknown lineage')
    monkeypatch.setattr(r.runner.session_store, 'clear_turn_active', lambda key, token: cleared.append((key, token)))
    run_runtime.release_unknown_turn_markers(r.runner)
    assert batches == [('foreign', 'absent', 'queued-tip', 'unknown')]
    assert cleared == [(r.entries[4].session_key, 'fixture-token')]


def test_validation_target_batch_preserves_selected_fallback_and_refusals():
    from gateway.session_native_recovery_routes import native_recovery_targets
    from persistence.core.errors import AuthorityRefusal
    refusal = AuthorityRefusal('permission_denied')

    def refused(ids):
        raise refusal

    authority = SimpleNamespace(persistence=SimpleNamespace(lineage=SimpleNamespace(tips=refused)))
    assert native_recovery_targets(authority, ('a', 'b')) == {'a': refusal, 'b': refusal}
    authority._selected_routing = object()
    assert native_recovery_targets(authority, ('a', 'b')) is None


@pytest.mark.asyncio
async def test_route_changed_while_batch_reads_cannot_reuse_the_old_owner(recovery):
    from gateway.run_runtime import recover_profile_native_sessions
    r = recovery
    authority = r.authorities[r.root]

    def owned(ids):
        r.entries[3].session_id = 'replacement'
        return {'queued-tip': ('queued', 'queued-tip'), 'unknown': ('unknown',)}

    authority.persistence.lineage = SimpleNamespace(owned_lineages=owned)
    await recover_profile_native_sessions(r.runner, authority)
    assert [sid for sid, _, _ in authority.recover_native_sessions.call_args.args[0]] == ['unknown']
