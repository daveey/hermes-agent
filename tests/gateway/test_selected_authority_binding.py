"""Explicit selected store/epoch custody; default and id-only ambiguity controls."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway import session_store_binding as binding
from gateway.session_authority import SessionAuthority, initialize_session_authority
from gateway.session_contract import SessionActor, SessionRef
from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal, StoreUnavailable
from tests.gateway import test_selected_routing_partition as routing_helpers

retained = routing_helpers.retained
mixed = routing_helpers.mixed
pytestmark = pytest.mark.asyncio


@pytest.fixture
def authority(mixed):
    m = mixed
    m.physical.scope = m.pin.scope
    m.physical.serves_same_store = lambda other: other is m.physical
    m.physical.admissions = SimpleNamespace(get=Mock(return_value=None))
    m.pin._bind().admissions = SimpleNamespace(get=Mock(return_value=None))
    runner = SimpleNamespace(session_store=m.store, adapters={}, _draining=False)
    return SessionAuthority(runner, profile_id=str(m.r.local.home), instance_id='test',
                            epoch=1717, persistence=m.pin, selected_routing=m.selected)


def test_exact_session_pair_and_default_are_distinct(authority, mixed):
    assert authority_persistence(authority, mixed.r.sid) is mixed.physical
    assert binding.epoch_for(authority, mixed.r.sid) == 605
    assert authority_persistence(authority, 'unrelated') is mixed.pin
    assert authority_persistence(authority) is mixed.pin
    assert binding.epoch_for(authority, 'unrelated') == 1717
    assert authority.logical_owner(mixed.r.sid) == mixed.r.sid
    assert authority.physical_target(SessionRef(authority.profile_id, mixed.r.sid)) == mixed.r.sid


@pytest.mark.parametrize('which', ['selected', 'default'])
def test_cold_admission_id_lookup_does_not_depend_on_waiters(authority, mixed, which):
    sid = mixed.r.sid if which == 'selected' else 'unrelated'
    store = mixed.physical if which == 'selected' else mixed.pin
    store.admissions.get.return_value = SimpleNamespace(target_session_id=sid)
    authority.waiters.clear()
    assert authority_persistence(authority, admission_id='a') is store
    mixed.physical.admissions.get.assert_called_once_with(admission_id='a')
    mixed.pin.admissions.get.assert_called_once_with(admission_id='a')


@pytest.mark.parametrize('damage', ['duplicate', 'missing', 'wrong_target', 'shadow_target', 'unavailable'])
def test_ambiguous_id_never_falls_back_or_writes(authority, mixed, damage):
    if damage != 'missing':
        mixed.physical.admissions.get.return_value = SimpleNamespace(target_session_id=mixed.r.sid)
    if damage == 'duplicate':
        mixed.pin.admissions.get.return_value = SimpleNamespace(target_session_id='other')
    if damage == 'wrong_target':
        mixed.physical.admissions.get.return_value.target_session_id = 'other'
    if damage == 'shadow_target':
        mixed.physical.admissions.get.return_value = None
        mixed.pin.admissions.get.return_value = SimpleNamespace(target_session_id=mixed.r.sid)
    if damage == 'unavailable':
        mixed.pin.admissions.get.side_effect = StoreUnavailable('candidate unavailable')
    with pytest.raises((AuthorityRefusal, StoreUnavailable)):
        binding.for_admission(authority, 'a')


@pytest.mark.parametrize('damage', ['none', 'missing', 'foreign', 'media'])
def test_selected_media_cleanup_never_sweeps_owner(authority, mixed, monkeypatch, damage):
    from gateway import session_ingress_media
    sweep = Mock(side_effect=AssertionError('whole physical owner sweep'))
    monkeypatch.setattr(session_ingress_media, 'release_admission_media', sweep)
    row = SimpleNamespace(target_session_id=mixed.r.sid, payload={})
    if damage == 'missing': row = None
    if damage == 'foreign': row.target_session_id = 'foreign'
    if damage == 'media':
        monkeypatch.setattr('session_rules.media.admission_media_references', lambda payload: ['media'])
    mixed.physical.admissions.get.return_value = row
    if damage == 'none':
        binding.release_media(authority, 'a', session_id=mixed.r.sid)
    else:
        with pytest.raises(AuthorityRefusal):
            binding.release_media(authority, 'a', session_id=mixed.r.sid)
    sweep.assert_not_called()


@pytest.mark.parametrize('capability', ['session:submit', 'session:control', 'session:respond', 'session:approve'])
def test_unqualified_selected_mutations_refuse_before_restore(authority, mixed, capability):
    actor = SessionActor('fixture', authority.profile_id, frozenset({capability}), 'test')
    with pytest.raises(AuthorityRefusal, match='permission_denied'):
        authority.authorize(actor, SessionRef(authority.profile_id, mixed.r.sid), capability)
    assert not authority.sessions


@pytest.mark.parametrize('epoch', [None, 606, True])
async def test_boot_refuses_stale_physical_epoch_before_any_default_allocation(mixed, monkeypatch, epoch):
    m = mixed
    m.physical.scope = m.pin.scope
    m.physical.serves_same_store = lambda other: other is m.physical
    m.physical.runtime = SimpleNamespace(current_epoch=Mock(return_value=epoch))
    m.physical.admissions = SimpleNamespace(recover_selected=Mock())
    begin = Mock(side_effect=AssertionError('default allocation before validation'))
    m.pin._bind().runtime = SimpleNamespace(begin_epoch=begin)
    runner = SimpleNamespace(session_store=m.store, adapters={}, _draining=False)
    with pytest.raises(AuthorityRefusal, match='stale_epoch'):
        await initialize_session_authority(runner, profile_id=str(m.r.local.home),
                                           instance_id='test', persistence=m.pin)
    begin.assert_not_called()
    m.physical.admissions.recover_selected.assert_not_called()


async def test_standard_initializer_recovers_only_selected_at_observed_epoch(mixed, monkeypatch):
    m = mixed
    m.physical.scope = m.pin.scope
    m.physical.serves_same_store = lambda other: other is m.physical
    m.physical.runtime = SimpleNamespace(current_epoch=Mock(return_value=605),
        begin_epoch=Mock(side_effect=AssertionError('physical allocation')))
    m.physical.admissions = SimpleNamespace(recover_selected=Mock(return_value=0),
        recover=Mock(side_effect=AssertionError('whole physical recovery')))
    local = m.pin._bind()
    local.runtime = SimpleNamespace(begin_epoch=Mock(return_value=1717))
    local.admissions = SimpleNamespace(recover=Mock(return_value=0))
    monkeypatch.setattr('gateway.session_unattended_unknown.settle_recovered_unattended', Mock())
    monkeypatch.setattr('gateway.session_authority.backfill_legacy_session_owners', Mock())
    monkeypatch.setattr('gateway.session_authority.backfill_compression_created_sources', Mock())
    monkeypatch.setattr('gateway.session_local_recovery.release_handed_off_receipts', Mock())
    monkeypatch.setattr('gateway.session_bot.release_superseded_bot_chat_at_boot', Mock())
    recover = AsyncMock()
    monkeypatch.setattr('gateway.session_local_startup.recover_local_sessions_async', recover)
    monkeypatch.setattr('gateway.session_detached.watch_routes', Mock())
    monkeypatch.setattr('gateway.session_cron.bind_owner', Mock())
    runner = SimpleNamespace(session_store=m.store, adapters={}, _draining=False)
    authority = await initialize_session_authority(runner, profile_id=str(m.r.local.home),
                                                   instance_id='test', persistence=m.pin)
    assert runner.session_authority is authority
    assert authority.epoch == 1717 and binding.epoch_for(authority, m.r.sid) == 605
    m.physical.admissions.recover_selected.assert_called_once_with(epoch=605, session_ids=[m.r.sid])
    m.physical.admissions.recover.assert_not_called()
    m.physical.runtime.begin_epoch.assert_not_called()
    local.admissions.recover.assert_called_once_with(epoch=1717)
    recover.assert_awaited_once_with(authority, initial=True)

def test_mixed_id_lookup_uses_explicit_label_custody_not_legacy_global_get(authority, mixed):
    row = SimpleNamespace(target_session_id=mixed.r.sid)
    mixed.physical.admissions.get.return_value = row
    mixed.pin.admissions.get.return_value = row  # legacy global CP GET observes same row
    mixed.pin._bind().admissions.get_label = Mock(return_value=None)
    assert binding.for_admission(authority, 'a').persistence is mixed.physical
    mixed.pin.admissions.get.assert_not_called()
    mixed.pin.admissions.get_label.assert_called_once_with(admission_id='a')
