"""Rollback keeps execution local but existing-session I/O stays home-scoped."""
from dataclasses import replace

import pytest

from persistence.aurora import AuroraBackend
from persistence.conversation.sessions import NewSession, SessionQuery, SessionWindow
from persistence.core.context import ProfileScope
from persistence.core.errors import CapabilityUnsupported, PersistenceError, StoreUnavailable
from tests.persistence.aurora import test_catalog_listing_physical as listing
from tests.persistence.aurora import test_session_lifecycle_physical as lifecycle

listing_cp = listing.cp
loopback_only = listing.loopback_only


class LifecycleTransport(lifecycle.Transport):
    def close(self):
        pass


def retained_home(ctx, monkeypatch):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    home = ctx.scope.profile_dir
    home.mkdir(parents=True)
    (home / 'install_id').write_text(ctx.coordination_owner.install_id + '\n')
    return home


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
        ctx = store.sessions.list_sessions.__self__._ctx
        assert ctx.coordination_owner.install_id == 'a'*32
        assert ctx.coordination_owner.profile_home == str(home)
        with pytest.raises(CapabilityUnsupported):
            ctx.transport.request('PATCH', '/v1/sessions/foreign', body={'hidden': True})
        with pytest.raises(PersistenceError):
            replace(ctx, scope=ProfileScope(tmp_path, 'default'))
    finally:
        backend.close()

class RollbackCreationTransport:
    def __init__(self):
        self.calls = []
        self.rows = {}

    def close(self):
        pass

    def request(self, method, path, **kw):
        self.calls.append((method, path, kw))
        if path == '/v1/runtime/epochs/latest':
            return {'epoch': 1717}
        if path == '/v1/coordination/runtime/latest':
            return {'epoch': None, 'revision': 0, 'instance_id': None}
        if path.endswith('/lifecycle-state'):
            assert 'physical_owner' not in kw['body']
            sid = path.split('/')[-2]
            self.rows[sid]['ended_at'] = 1700100000.
            return {'updated': True, 'session': {'identity': {'id': sid}}}
        if path.startswith('/v1/sessions/'):
            sid = path.rsplit('/', 1)[-1]
            if method == 'GET':
                return {'session': self.rows.get(sid), 'lineage': []}
            if method == 'PUT':
                assert 'physical_owner' not in kw['body']
                self.rows[sid] = dict(kw['body'], id=sid)
                return {'session': self.rows[sid]}
        raise AssertionError((method, path, kw))


@pytest.mark.parametrize('exclusive', [False, True])
def test_rollback_creation_keeps_label_epoch_without_physical_epoch(tmp_path, monkeypatch, exclusive):
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    (tmp_path / 'install_id').write_text('a'*32 + '\n')
    transport = RollbackCreationTransport()
    backend = AuroraBackend(transport=transport)
    try:
        store = backend.open(ProfileScope(tmp_path, 'default'))
        assert store.runtime.current_epoch() == 1717
        if exclusive:
            assert store.sessions.create_exclusive('fresh', source='cli').session_id == 'fresh'
        else:
            assert store.sessions.create(NewSession(session_id='fresh', source='cli')) == 'fresh'
        assert store.sessions.get('fresh').source == 'cli'
        store.sessions.end('fresh', 'done')
        assert store.sessions.get('fresh').ended_at == 1700100000.
        assert all(not path.startswith('/v1/coordination/') for _, path, _ in transport.calls)
        assert len(transport.rows) == 1
        assert backend._physical == {}
    finally:
        backend.close()