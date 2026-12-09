"""Rollback keeps execution local but existing-session I/O stays home-scoped."""
from dataclasses import replace

import pytest

from persistence.aurora import AuroraBackend
from persistence.aurora.coordination_cp.transport import PhysicalTransport
from persistence.conversation.sessions import SessionQuery, SessionWindow
from persistence.core.context import ProfileScope
from persistence.core.errors import AuthorityRefusal, CapabilityUnsupported, PersistenceError, StoreUnavailable
from tests.persistence.aurora import test_catalog_listing_physical as listing
from tests.persistence.aurora import test_session_flags_physical as flags
from tests.persistence.aurora import test_session_lifecycle_physical as lifecycle

flags_cp = flags.cp
listing_cp = listing.cp
loopback_only = flags.loopback_only


class LifecycleTransport(lifecycle.Transport):
    def close(self):
        pass


def retained_home(ctx, monkeypatch):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    home = ctx.scope.profile_dir
    home.mkdir(parents=True)
    (home / 'install_id').write_text(ctx.coordination_owner.install_id + '\n')
    return home


@pytest.mark.parametrize('verb', ['archive', 'pin', 'hide', 'read'])
def test_rollback_public_flags_use_retained_owner_not_generic_patch(flags_cp, monkeypatch, verb):
    cp = flags_cp
    home = retained_home(cp.ctx, monkeypatch)
    before = [dict(row) for row in cp.sessions]
    backend = AuroraBackend(transport=cp.ctx.transport)
    try:
        store = backend.open(cp.ctx.scope)
        assert store._owner is None
        assert backend.coordination_owner(cp.ctx.scope) is None
        assert store.sessions._ctx.coordination_owner == cp.ctx.coordination_owner
        assert isinstance(store.sessions._ctx.transport, PhysicalTransport)
        for name in ('runtime', 'admissions', 'messages', 'coordination', 'bindings'):
            assert getattr(store, name)._ctx.coordination_owner is None
        assert backend._physical == {}
        flags.action(store.sessions, verb)
        assert cp.commits == 1
        assert cp.sessions != before
        assert [p for p, _ in cp.requests] == [
            '/v1/coordination/runtime/latest', flags.READ, flags.WRITE,
        ]
        assert not list(home.glob('*.db'))
    finally:
        backend.close()


def test_rollback_listing_uses_owner_scoped_pages_not_global_label_scan(listing_cp, monkeypatch):
    cp = listing_cp
    retained_home(cp.ctx, monkeypatch)
    with listing.database('normal') as conn:
        cp.value = listing.wire(conn)
    backend = AuroraBackend(transport=cp.ctx.transport)
    try:
        store = backend.open(cp.ctx.scope)
        rows = store.sessions.list_sessions(SessionQuery(), SessionWindow(limit=20))
        assert rows
        assert all(body['install_id'] == 'b'*32 and body['profile_home'] == str(cp.ctx.scope.profile_dir)
                   for _, body in cp.requests)
        assert all(path.startswith('/v1/coordination/') for path, _ in cp.requests)
        assert not any(path.endswith('/epochs') for path, _ in cp.requests)
    finally:
        backend.close()


@pytest.mark.parametrize('readonly', [False, True])
@pytest.mark.parametrize('failure', ['owner_mismatch', 'stale_epoch', 'storage_unavailable'])
def test_rollback_write_refusal_never_retries_or_downgrades(flags_cp, monkeypatch, readonly, failure):
    cp = flags_cp
    retained_home(cp.ctx, monkeypatch)
    cp.read_reply = 409, dict(detail=dict(reason=failure))
    backend = AuroraBackend(transport=cp.ctx.transport, read_only=readonly)
    try:
        store = backend.open(cp.ctx.scope)
        with pytest.raises(PersistenceError):
            store.sessions.set_hidden('root', True)
        assert cp.commits == 0
        assert all(path.startswith('/v1/coordination/') for path, _ in cp.requests)
        assert sum(path == flags.READ for path, _ in cp.requests) == (0 if readonly else 1)
        if readonly:
            assert cp.requests == []
    finally:
        backend.close()


@pytest.mark.parametrize('epoch', [7, None])
def test_rollback_end_sends_actual_epoch_without_allocating(tmp_path, monkeypatch, epoch):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    (tmp_path / 'install_id').write_text('a'*32 + '\n')
    transport = LifecycleTransport()
    transport.epoch = epoch
    backend = AuroraBackend(transport=transport)
    try:
        store = backend.open(ProfileScope(tmp_path, 'default'))
        if epoch is None:
            with pytest.raises(AuthorityRefusal, match='stale_epoch'):
                store.sessions.end('session', 'done')
            assert len(transport.calls) == 1
        else:
            store.sessions.end('session', 'done')
            assert transport.calls[-1][2]['body']['physical_owner'] == dict(
                install_id='a'*32, profile_home=str(tmp_path), epoch=7)
        assert [p for _, p, _ in transport.calls] == [
            '/v1/coordination/runtime/latest',
        ] + ([] if epoch is None else ['/v1/sessions/session/lifecycle-state'])
    finally:
        backend.close()


def test_rollback_owner_validation_never_mints_or_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    backend = AuroraBackend(transport=LifecycleTransport())
    try:
        scope = ProfileScope(tmp_path, 'default')
        assert backend.open(scope).sessions._ctx.coordination_owner is None
        assert not (tmp_path / 'install_id').exists()
        (tmp_path / 'install_id').write_text('not-an-identity\n')
        with pytest.raises(StoreUnavailable):
            backend.open(scope)
        (tmp_path / 'install_id').unlink()
        (tmp_path / 'install_id').mkdir()
        with pytest.raises(StoreUnavailable):
            backend.open(scope)
    finally:
        backend.close()


def test_rollback_named_profile_uses_target_root_and_refuses_unported_routes(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    (tmp_path / 'install_id').write_text('a'*32 + '\n')
    home = tmp_path / 'profiles' / 'coder'
    home.mkdir(parents=True)
    backend = AuroraBackend(transport=LifecycleTransport())
    try:
        store = backend.open(ProfileScope(home, 'coder'))
        ctx = store.sessions._ctx
        assert ctx.coordination_owner.install_id == 'a'*32
        assert ctx.coordination_owner.profile_home == str(home)
        with pytest.raises(CapabilityUnsupported):
            ctx.transport.request('PATCH', '/v1/sessions/foreign', body={'hidden': True})
        with pytest.raises(PersistenceError):
            replace(ctx, scope=ProfileScope(tmp_path, 'default'))
    finally:
        backend.close()
