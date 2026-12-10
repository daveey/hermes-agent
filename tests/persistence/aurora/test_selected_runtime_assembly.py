"""Explicit selected physical assembly never changes the home's rollback default."""
import sqlite3

import pytest

from persistence import ProfileScope
from persistence.aurora import AuroraBackend
from persistence.aurora._transport import AuroraTransport
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable
import persistence_assembly as assembly
from tests.persistence.aurora import test_public_runtime_owner as helpers
from tests.persistence.aurora.test_runtime_physical import Wire, latest

install = helpers.install


@pytest.fixture(autouse=True)
def no_sqlite(monkeypatch):
    def veto(*args, **kwargs):
        pytest.fail('Selected physical assembly touched SQLite, including memory')
    monkeypatch.setattr(sqlite3, 'connect', veto)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', veto)


@pytest.mark.parametrize('readonly', [False, True])
@pytest.mark.parametrize('primary', [False, True])
def test_explicit_physical_handle_preserves_default_rollback(install, monkeypatch, readonly, primary):
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1' if primary else '0')
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    scope = ProfileScope(install, 'diagnostic-label')
    wire = Wire([latest(605, 8)])
    backend = AuroraBackend(transport=AuroraTransport(wire), read_only=readonly)
    try:
        default = backend.open(scope)
        selected = backend.open_physical(scope)
        assert (default._owner is not None) == primary
        assert default.sessions._ctx.coordination_owner is None
        assert selected._owner is not None
        assert selected.scope == default.scope and selected.read_only is readonly
        assert not selected.serves_same_store(default)
        assert not default.serves_same_store(selected)
        assert selected.serves_same_store(backend.open_physical(scope))
        assert selected.runtime.current_epoch() == 605
        assert [path for _, path, _ in wire.calls] == ['/v1/coordination/runtime/latest/conditional/read']
        for name in ('sessions', 'runtime', 'admissions', 'messages'):
            assert getattr(selected, name)._ctx.coordination_owner == selected._owner
        assert selected.bindings._ctx.coordination_owner == selected._owner
        assert (backend.open(scope)._owner is not None) == primary
        assert not list(install.rglob('*.db'))
    finally:
        backend.close()


def test_explicit_physical_missing_identity_never_uses_label(install, monkeypatch):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    (install / 'install_id').unlink()
    wire = Wire([])
    backend = AuroraBackend(transport=AuroraTransport(wire))
    try:
        with pytest.raises(StoreUnavailable):
            backend.open_physical(ProfileScope(install, 'default'))
        assert wire.calls == []
        assert not (install / 'install_id').exists()
    finally:
        backend.close()


def selected(install, replies, *, readonly=False, physical=True):
    wire = Wire(replies)
    backend = AuroraBackend(transport=AuroraTransport(wire), read_only=readonly)
    scope = ProfileScope(install, 'label-1717')
    store = backend.open_physical(scope) if physical else backend.open(scope)
    return backend, store, wire


def test_selected_recovery_uses_original_owner_and_literal_ids(install, monkeypatch):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    backend, store, wire = selected(install, [dict(recovered=1, recovered_workers=2)])
    try:
        assert store.admissions.recover_selected(epoch=605, session_ids=[' literal ', 'é']) == 1
        assert wire.calls == [('POST', '/v1/runtime/recover', dict(
            query={},
            body=dict(epoch=605, profile_name='label-1717', session_ids=[' literal ', 'é'],
                      physical_owner=dict(install_id='a'*32, profile_home=str(install)))))]
    finally:
        backend.close()


@pytest.mark.parametrize('ids', [None, [], (), {'sid'}, 'sid', ['sid', 'sid'], [''], [1],
    [True], [None], ['a\x00b'], ['\ud800'], ['x'*1025], [str(i) for i in range(1001)]])
def test_selected_recovery_invalid_selection_refuses_before_http(install, ids):
    backend, store, wire = selected(install, [])
    try:
        with pytest.raises(PermanentStoreError):
            store.admissions.recover_selected(epoch=605, session_ids=ids)
        assert wire.calls == []
    finally:
        backend.close()


@pytest.mark.parametrize('epoch', [None, True, 0, -1, 2**63, '605'])
def test_selected_recovery_invalid_epoch_refuses_before_http(install, epoch):
    backend, store, wire = selected(install, [])
    try:
        with pytest.raises(PermanentStoreError):
            store.admissions.recover_selected(epoch=epoch, session_ids=['sid'])
        assert wire.calls == []
    finally:
        backend.close()


@pytest.mark.parametrize('ack', [None, {}, {'recovered': 0},
    {'recovered': True, 'recovered_workers': 0}, {'recovered': 0, 'recovered_workers': -1},
    {'recovered': '0', 'recovered_workers': 0}, {'recovered': 0, 'recovered_workers': 0, 'extra': 0}])
def test_selected_recovery_unknown_ack_never_replays(install, ack):
    backend, store, wire = selected(install, [ack])
    try:
        with pytest.raises(PermanentStoreError):
            store.admissions.recover_selected(epoch=605, session_ids=['sid'])
        assert len(wire.calls) == 1
    finally:
        backend.close()


@pytest.mark.parametrize('error', [StoreUnavailable('lost ACK'), AuthorityRefusal('stale_epoch')])
def test_selected_recovery_refusal_or_lost_ack_is_not_retried(install, error):
    backend, store, wire = selected(install, [error])
    try:
        with pytest.raises(type(error)):
            store.admissions.recover_selected(epoch=605, session_ids=['sid'])
        assert len(wire.calls) == 1
    finally:
        backend.close()


@pytest.mark.parametrize('physical,readonly', [(False, False), (True, True)])
def test_selected_recovery_never_uses_rollback_or_readonly(install, monkeypatch, physical, readonly):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    backend, store, wire = selected(install, [], readonly=readonly, physical=physical)
    try:
        with pytest.raises(PermanentStoreError):
            store.admissions.recover_selected(epoch=605, session_ids=['sid'])
        assert wire.calls == []
    finally:
        backend.close()


@pytest.mark.parametrize('physical_first', [False, True])
def test_public_handles_share_lifetime_not_authority(install, monkeypatch, physical_first):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    wire = Wire([latest(605, 8), {'epoch': 1717}])
    backend = AuroraBackend(transport=AuroraTransport(wire))
    builds = []
    def build(provider, stores):
        assert provider == 'aurora'
        builds.append(provider)
        return backend
    monkeypatch.setattr(assembly, '_assemble', build)
    scope = ProfileScope(install, 'default')
    handles = [assembly.open_persistence(scope, physical=physical_first),
               assembly.open_persistence(scope, physical=not physical_first)]
    physical, rollback = handles if physical_first else list(reversed(handles))
    try:
        assert physical.runtime.current_epoch() == 605
        assert not physical.serves_same_store(rollback)
        physical.close()
        assert not backend._closed
        assert rollback.runtime.current_epoch() == 1717
        rollback.close()
        assert backend._closed
        with pytest.raises(RuntimeError, match='after close'):
            physical.runtime.current_epoch()
        assert builds == ['aurora']
        assert [call[1] for call in wire.calls] == [
            '/v1/coordination/runtime/latest/conditional/read', '/v1/runtime/epochs/latest']
    finally:
        for handle in handles:
            handle.close()


def test_public_physical_open_never_assembles_sqlite(install, monkeypatch):
    from persistence.core.errors import CapabilityUnsupported
    (install / 'config.yaml').write_text('persistence:\n  provider: sqlite\n')
    def veto(*args, **kwargs):
        pytest.fail('Physical request assembled a nonphysical backend')
    monkeypatch.setattr(assembly, '_assemble', veto)
    with assembly.open_persistence(ProfileScope(install, 'default'), physical=True) as store:
        with pytest.raises(CapabilityUnsupported, match='physical_owner'):
            store.runtime.current_epoch()


def test_closed_backend_refuses_explicit_handle(install):
    wire = Wire([])
    backend = AuroraBackend(transport=AuroraTransport(wire))
    backend.close()
    with pytest.raises(StoreUnavailable, match='closed'):
        backend.open_physical(ProfileScope(install, 'default'))
    assert wire.calls == []


def test_selected_recovery_accepts_exact_bounds(install):
    backend, store, wire = selected(install, [dict(recovered=0, recovered_workers=0)])
    ids = ['x'*1024, *[str(i) for i in range(999)]]
    try:
        assert store.admissions.recover_selected(epoch=2**63-1, session_ids=ids) == 0
        assert wire.calls[0][2]['body']['session_ids'] == ids
    finally:
        backend.close()
