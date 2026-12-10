"""Public installed-home epoch assembly; external CP replies are controlled fixtures."""
import sqlite3

import pytest

import persistence_assembly as assembly
from persistence import ProfileScope
from persistence.aurora import AuroraBackend
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PermanentStoreError, StoreUnavailable
from tests.persistence.aurora.test_runtime_physical import Wire, latest


@pytest.fixture(autouse=True)
def no_sqlite(monkeypatch):
    def veto(*args, **kwargs):
        pytest.fail('Runtime assembly touched SQLite, including memory')
    monkeypatch.setattr(sqlite3, 'connect', veto)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', veto)


@pytest.fixture
def install(tmp_path, monkeypatch, physical_owner_enabled):
    root = tmp_path / 'install'
    root.mkdir()
    (root / 'install_id').write_text('a' * 32 + '\n', encoding='utf-8')
    (root / 'config.yaml').write_text('persistence:\n  provider: aurora\n', encoding='utf-8')
    monkeypatch.setenv('HERMES_HOME', str(root))
    for flag in ('HERMES_AURORA_PRIMARY', 'HERMES_AURORA_SESSIONS'):
        monkeypatch.delenv(flag, raising=False)
    return root


@pytest.mark.parametrize('named', [False, True])
def test_public_open_binds_physical_owner_and_never_emits_legacy_epochs(install, named):
    home = install / 'profiles' / 'work' if named else install
    home.mkdir(parents=True, exist_ok=True)
    wire = Wire([latest(), {'epoch': 2, 'revision': 5, 'instance_id': 'new'}, latest(2, 5)])
    backend = AuroraBackend(transport=AuroraTransport(wire))
    try:
        store = backend.open(ProfileScope(home, 'same-label'))
        assert store.runtime._ctx.coordination_owner == Owner('a' * 32, str(home))
        assert store.runtime.begin_epoch(instance_id='new') == 2
        assert store.runtime.current_epoch() == 2
        assert [path for _, path, _ in wire.calls] == [
            '/v1/coordination/runtime/latest/conditional/read', '/v1/coordination/runtime/epochs',
            '/v1/coordination/runtime/latest/conditional/read',
        ]
        assert all(call[2]['body']['profile_home'] == str(home) for call in wire.calls)
        assert all(call[2]['body']['install_id'] == 'a' * 32 for call in wire.calls)
    finally:
        backend.close()


def test_home_selection_assembled_without_sqlite(install, monkeypatch):
    import persistence.aurora._backend as backend_module

    wire = Wire([latest(), {'epoch': 2, 'revision': 5, 'instance_id': 'new'}])
    monkeypatch.setattr(backend_module, 'AuroraTransport', lambda: AuroraTransport(wire))
    with assembly.open_persistence(ProfileScope(install, 'default')) as store:
        assert store.runtime.begin_epoch(instance_id='new') == 2
    assert not list(install.rglob('*.db'))
    sibling = install / 'profiles' / 'local'
    sibling.mkdir(parents=True)
    assert assembly.store_location(ProfileScope(sibling, 'local')) == sibling / 'state.db'


def test_canonical_scope_not_launch_home_selects_identity(install, tmp_path):
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'install_id').write_text('b' * 32, encoding='utf-8')
    alias = tmp_path / 'alias'
    alias.symlink_to(other, target_is_directory=True)
    backend = AuroraBackend(transport=AuroraTransport(Wire([])))
    try:
        store = backend.open(ProfileScope(alias, 'default'))
        assert store.runtime._ctx.coordination_owner == Owner('b' * 32, str(other))
    finally:
        backend.close()


def test_wrong_home_refuses_in_public_constructor(install, monkeypatch):
    monkeypatch.setattr(Owner, 'existing', classmethod(lambda cls, root, scope: Owner('a' * 32, str(install / 'foreign'))))
    wire = Wire([])
    backend = AuroraBackend(transport=AuroraTransport(wire))
    try:
        with pytest.raises(PermanentStoreError, match='bound profile home'):
            backend.open(ProfileScope(install, 'default'))
        assert wire.calls == []
    finally:
        backend.close()


@pytest.mark.parametrize('identity', ['', 'not-an-install', 'A' * 32])
def test_installed_invalid_identity_never_downgrades(install, identity):
    (install / 'install_id').write_text(identity, encoding='utf-8')
    wire = Wire([])
    backend = AuroraBackend(transport=AuroraTransport(wire))
    try:
        with pytest.raises(StoreUnavailable):
            backend.open(ProfileScope(install, 'default'))
        assert wire.calls == []
    finally:
        backend.close()


def test_owned_cp_failure_never_downgrades(install):
    error = StoreUnavailable('dead CP')
    wire = Wire([error])
    backend = AuroraBackend(transport=AuroraTransport(wire))
    try:
        store = backend.open(ProfileScope(install, 'default'))
        with pytest.raises(StoreUnavailable):
            store.runtime.begin_epoch(instance_id='new')
        assert [path for _, path, _ in wire.calls] == ['/v1/coordination/runtime/latest/conditional/read']
        assert not list(install.rglob('*.db'))
    finally:
        backend.close()


@pytest.mark.parametrize('kind', ['directory', 'dangling', 'denied'])
def test_unreadable_existing_identity_refuses(install, monkeypatch, kind):
    from pathlib import Path

    identity = install / 'install_id'
    identity.unlink()
    if kind == 'directory':
        identity.mkdir()
    elif kind == 'dangling':
        identity.symlink_to(install / 'missing')
    else:
        original = Path.lstat

        def denied(path, *args, **kwargs):
            if path == identity:
                raise PermissionError('fixture denied identity metadata')
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'lstat', denied)
    wire = Wire([])
    backend = AuroraBackend(transport=AuroraTransport(wire))
    try:
        with pytest.raises(StoreUnavailable, match='identity is unavailable'):
            backend.open(ProfileScope(install, 'default'))
        assert wire.calls == []
    finally:
        backend.close()


def test_public_owned_reader_observes_but_never_allocates(install):
    wire = Wire([latest()])
    backend = AuroraBackend(transport=AuroraTransport(wire), read_only=True)
    try:
        store = backend.open(ProfileScope(install, 'default'))
        assert store.runtime.current_epoch() == 1
        with pytest.raises(PermanentStoreError, match='read-only'):
            store.runtime.begin_epoch(instance_id='forbidden')
        assert [path for _, path, _ in wire.calls] == ['/v1/coordination/runtime/latest/conditional/read']
    finally:
        backend.close()


def test_disposable_home_requires_explicit_existing_physical_identity(tmp_path, physical_owner_enabled):
    wire = Wire([])
    backend = AuroraBackend(transport=AuroraTransport(wire))
    try:
        with pytest.raises(StoreUnavailable):
            backend.open(ProfileScope(tmp_path, 'default'))
        assert wire.calls == []
        assert not (tmp_path / 'install_id').exists()
        assert not list(tmp_path.rglob('*.db'))
    finally:
        backend.close()
