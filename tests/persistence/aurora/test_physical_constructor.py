"""Public physical-owner assembly, adapted from isolated-source qualification.

The old qualification transport only implemented profile-label epochs. This
fixture implements the existing physical endpoints; it never remaps a profile.
"""
from __future__ import annotations

import copy
import sqlite3
import sqlite3.dbapi2

import pytest

from persistence import ProfileScope
from persistence.aurora import AuroraBackend
from persistence.core.errors import PermanentStoreError, StoreUnavailable


class PhysicalWire:
    base_url = 'http://127.0.0.1:4'

    def __init__(self):
        self.calls = []
        self.epochs = {}
        self.metadata = {}
        self.legacy_epochs = {}
        self._closed = False

    def request(self, method, path, *, body=None, query=None, **kwargs):
        self.calls.append((method, path, copy.deepcopy(body), copy.deepcopy(query)))
        data = body if body is not None else query
        if path == '/v1/runtime/epochs':
            value = self.legacy_epochs.get(data['profile_name'], 0)+1
            self.legacy_epochs[data['profile_name']] = value
            return {'epoch': value}
        if path == '/v1/runtime/epochs/latest':
            return {'epoch': self.legacy_epochs.get(data['profile_name'])}
        owner = (data['install_id'], data['profile_home'])
        if path == '/v1/coordination/runtime/latest':
            return self.epochs.get(owner, dict(epoch=None, revision=0))
        if path == '/v1/coordination/runtime/epochs':
            before = self.epochs.get(owner, dict(epoch=None, revision=0))
            assert body['expected_revision'] == before['revision']
            out = dict(epoch=(before['epoch'] or 0)+1, revision=before['revision']+1,
                       instance_id=body['instance_id'])
            self.epochs[owner] = out
            return dict(out)
        assert path == '/v1/coordination/state-meta'
        key = (*owner, data['key'])
        if method == 'PUT':
            self.metadata[key] = data['value']
            return {'ok': True}
        assert method == 'GET'
        return {'value': self.metadata.get(key)}

    def close(self):
        self._closed = True


def home_scope(tmp_path, name='default'):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / 'install_id').write_text('a'*32+'\n')
    return ProfileScope(profile_dir=tmp_path, name=name)


@pytest.fixture
def no_sqlite(monkeypatch):
    def veto(*args, **kwargs):
        pytest.fail('PUBLIC_CONSTRUCTOR_SQLITE: '+str(args[0]))
    monkeypatch.setattr(sqlite3, 'connect', veto)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', veto)


def test_public_constructor_routes_metadata_to_existing_cp_owner(tmp_path, no_sqlite):
    scope = home_scope(tmp_path / 'isolated')
    wire = PhysicalWire()
    backend = AuroraBackend(transport=wire)
    try:
        store = backend.open(scope)
        store.state_meta.set('operational', 'value')
        assert store.state_meta.get('operational') == 'value'
        assert store.runtime.current_epoch() is None
        assert store.scope.name == 'default'
        assert not (scope.profile_dir / 'aurora-coordination.db').exists()
        assert not (scope.profile_dir / 'state.db').exists()
        assert not any(path.endswith('/epochs') for _, path, _, _ in wire.calls)
    finally:
        backend.close()


@pytest.mark.parametrize('second_name', ['default', 'different-logical-profile'])
def test_same_profile_distinct_physical_home_preserves_first_epoch(tmp_path, no_sqlite, second_name):
    wire = PhysicalWire()
    backend = AuroraBackend(transport=wire)
    try:
        first = backend.open(home_scope(tmp_path / 'persistent'))
        second = backend.open(home_scope(tmp_path / 'isolated', second_name))
        original = first.runtime.begin_epoch(instance_id='persistent-gateway')
        second.runtime.begin_epoch(instance_id='isolated-gateway')
        assert first.runtime.current_epoch() == original
        assert first.scope.name == 'default' and second.scope.name == second_name
        assert len(wire.epochs) == 2
        assert all('profile_name' not in body for _, _, body, _ in wire.calls if body)
        first.state_meta.set('canonical-session-id', 'unchanged')
        assert second.state_meta.get('canonical-session-id') is None
        assert second.runtime.begin_epoch(instance_id='isolated-successor') == 2
        assert first.runtime.current_epoch() == original
    finally:
        backend.close()


@pytest.mark.parametrize('identity', [None, '', 'malformed', 'b'*32+'\n\n'])
def test_missing_or_invalid_identity_refuses_without_minting(tmp_path, no_sqlite, identity):
    tmp_path = tmp_path / 'requested-home'
    tmp_path.mkdir()
    if identity is not None:
        (tmp_path / 'install_id').write_text(identity)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    wire = PhysicalWire()
    backend = AuroraBackend(transport=wire)
    try:
        with pytest.raises(StoreUnavailable):
            backend.open(ProfileScope(profile_dir=tmp_path, name='default'))
        assert not wire.calls
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    finally:
        backend.close()


def test_reader_and_closed_repository_never_allocate_or_write(tmp_path, no_sqlite):
    scope = home_scope(tmp_path)
    wire = PhysicalWire()
    backend = AuroraBackend(transport=wire, read_only=True)
    store = backend.open(scope)
    assert store.runtime.current_epoch() is None
    assert store.state_meta.get('absent') is None
    count = len(wire.calls)
    with pytest.raises(PermanentStoreError):
        store.state_meta.set('key', 'value')
    with pytest.raises(PermanentStoreError):
        store.runtime.begin_epoch(instance_id='not-authorized')
    assert len(wire.calls) == count
    backend.close()
    with pytest.raises(StoreUnavailable):
        store.state_meta.get('absent')
    assert len(wire.calls) == count


def test_named_profile_uses_its_requested_root_not_process_home(tmp_path, no_sqlite, monkeypatch):
    root = tmp_path / 'requested'
    root.mkdir()
    (root / 'config.yaml').write_text('persistence:\n  provider: aurora\n')
    (root / 'install_id').write_text('b'*32+'\n')
    target = root / 'profiles' / 'worker'
    target.mkdir(parents=True)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'unrelated-launch-home'))
    wire = PhysicalWire()
    backend = AuroraBackend(transport=wire)
    try:
        store = backend.open(ProfileScope(profile_dir=target, name='worker'))
        assert store.runtime.current_epoch() is None
        assert wire.calls[-1][2] == {'install_id': 'b'*32, 'profile_home': str(target)}
    finally:
        backend.close()


@pytest.mark.parametrize('existing_epoch', [None, 1])
def test_worker_registration_cannot_mint_or_promote_public_runtime_epoch(tmp_path, no_sqlite, existing_epoch):
    from tests.persistence.aurora import worker_graph_helpers as helpers
    from persistence.core.errors import AuthorityRefusal

    class GraphWire(PhysicalWire):
        def __init__(self):
            super().__init__()
            self.snapshot = helpers.empty()
            if existing_epoch is not None:
                self.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=existing_epoch, instance_id='gateway')]

        def request(self, method, path, **kwargs):
            self.calls.append((method, path, copy.deepcopy(kwargs)))
            if path == '/v1/coordination/worker-graph/pages':
                from hermes_cli.control_plane import ControlPlaneError
                raise StoreUnavailable('legacy fixture has no batch route') from ControlPlaneError(
                    'legacy fixture has no batch route', status=404)
            assert path == '/v1/coordination/worker-graph/page'
            domain, label = kwargs['body']['table'].split('.')
            return dict(revisions=copy.deepcopy(self.snapshot['revisions']),
                rows=copy.deepcopy(self.snapshot[domain][label]), next=None)

    wire = GraphWire()
    before = copy.deepcopy(wire.snapshot)
    backend = AuroraBackend(transport=wire)
    try:
        store = backend.open(home_scope(tmp_path / 'owner'))
        with pytest.raises(AuthorityRefusal, match='stale_epoch'):
            store.worker_executions.register(epoch=2, execution_id='root', session_id='canonical-session',
                generation=1, kind='kanban', adoption_secret='fixture-adoption-secret')
        assert wire.snapshot == before
        assert len(wire.calls) == len(helpers.TABLES) + 1
    finally:
        backend.close()


def test_dead_cp_propagates_once_without_path_writes_or_fallback(tmp_path, no_sqlite):
    class DeadWire(PhysicalWire):
        def request(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            raise StoreUnavailable('fixture dead CP')

    scope = home_scope(tmp_path / 'owner')
    before = {p.name: p.read_bytes() for p in scope.profile_dir.iterdir()}
    wire = DeadWire()
    backend = AuroraBackend(transport=wire)
    try:
        store = backend.open(scope)
        with pytest.raises(StoreUnavailable, match='fixture dead CP'):
            store.state_meta.get('key')
        assert len(wire.calls) == 1
        assert {p.name: p.read_bytes() for p in scope.profile_dir.iterdir()} == before
    finally:
        backend.close()



def test_store_equality_and_readiness_cache_include_existing_install_identity(tmp_path, no_sqlite, monkeypatch):
    from persistence.aurora import _backend

    monkeypatch.setattr(_backend, '_PROBE_OK_CACHE', {})
    monkeypatch.setattr(_backend, '_probe_cache_key', lambda transport, identity: ('fixture-url', identity))
    scope = home_scope(tmp_path / 'owner')
    other = home_scope(tmp_path / 'other')
    wire = PhysicalWire()
    first_backend = AuroraBackend(transport=wire)
    second_backend = AuroraBackend(transport=wire)
    try:
        first = first_backend.open(scope)
        first.ready()
        first.ready()
        assert len(wire.calls) == 1
        different_home = first_backend.open(other)
        different_home.ready()
        assert len(wire.calls) == 2
        assert not first.serves_same_store(different_home)
        (scope.profile_dir / 'install_id').write_text('b'*32+'\n')
        replacement = second_backend.open(scope)
        assert not first.serves_same_store(replacement)
        replacement.ready()
        assert len(wire.calls) == 3
        assert wire.calls[-1][2]['install_id'] == 'b'*32
        assert first.health.probe().status == 'ok'
        assert replacement.health.probe().status == 'ok'
        assert len(wire.calls) == 3
    finally:
        first_backend.close()
        second_backend.close()

pytestmark = pytest.mark.usefixtures("physical_owner_enabled")
