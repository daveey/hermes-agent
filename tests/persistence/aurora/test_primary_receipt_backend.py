"""Aurora-primary binding reads must not select the retired local rollback store."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from persistence.aurora._backend import AuroraBackend
from persistence.aurora._transport import AuroraTransport
from persistence.core.context import ProfileScope
from persistence.core.errors import AuthorityRefusal, CapabilityUnsupported
from tests.persistence.aurora.test_binding_receipts_physical import receipt


class ReceiptTransport(AuroraTransport):
    def __init__(self, value, *, physical_readers=True):
        self.value = value
        self.physical_readers = physical_readers
        self.calls = []
        self._closed = False
        self._client = None

    @property
    def base_url(self):
        return 'http://127.0.0.1:8780'

    def request(self, method, path, *, body=None, **kwargs):
        self.calls.append((method, path, kwargs.get('query')))
        assert method == 'GET'
        if path.endswith('/home-cutover-policy'):
            from persistence.aurora.home_cutover import hostname
            return {'host': hostname(), 'profile_home': kwargs['query']['profile_home'],
                    'physical_owner': self.physical_readers, 'configured': True, 'revision': 1}
        assert path == '/v1/state/session-receipts/logical'
        if isinstance(self.value, Exception):
            raise self.value
        return {'receipt': self.value} if self.value is not None else None

    def close(self):
        self._closed = True


@pytest.mark.parametrize('primary_source', ['process', 'root_file', 'profile_file'])
@pytest.mark.parametrize('profile', ['default', 'coder'])
@pytest.mark.parametrize('present', [True, False])
@pytest.mark.parametrize('physical_readers', [True, False])
def test_primary_receipt_uses_aurora_without_local_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, primary_source: str, profile: str, present: bool,
    physical_readers: bool,
):
    root = tmp_path / 'home'
    root.mkdir()
    (root / 'install_id').write_text('a' * 32 + '\n')
    (root / 'state.db').touch()
    home = root if profile == 'default' else root / 'profiles' / profile
    home.mkdir(parents=True, exist_ok=True)
    (home / 'state.db').touch()
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.delenv('HERMES_AURORA_PHYSICAL_OWNER', raising=False)

    monkeypatch.delenv('HERMES_AURORA_PRIMARY', raising=False)
    if primary_source == 'process':
        monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    else:
        target = root if primary_source == 'root_file' else home
        (target / 'aurora-cp.env').write_text('HERMES_AURORA_PRIMARY=1\n')
    scope = ProfileScope(profile_dir=home, name=profile)
    transport = ReceiptTransport(json.dumps(receipt()) if present else None, physical_readers=physical_readers)
    backend = AuroraBackend(transport=transport)

    assert not hasattr(backend, 'local')
    try:
        store = backend.open(scope)
        assert backend.coordination_owner(scope) == store._owner
        assert store._owner is None
        assert store.runtime._ctx.coordination_owner == store._owner
        assert store.admissions._ctx.coordination_owner == store._owner
        control_owner = store.runtime._ctx.runtime_scope
        assert control_owner is not None
        assert control_owner.install_id == 'a' * 32
        assert control_owner.profile_home == str(home.resolve())
        assert store.runtime._ctx.runtime_scope == control_owner
        assert store.admissions._ctx.runtime_scope == control_owner
        assert store.sessions._ctx.coordination_owner is None
        assert store.messages._ctx.coordination_owner is None
        if present:
            saved = store.bindings.receipt('logical')
            assert saved.session_id == 'logical'
            assert dict(saved.policy) == receipt()['policy']
        else:
            with pytest.raises(AuthorityRefusal, match='storage_unavailable'):
                store.bindings.receipt('logical')
        assert transport.calls == [
            ('GET', '/v1/state/session-receipts/logical', {
            'install_id': 'a' * 32, 'profile_home': str(home.resolve()),
        })]
        assert (root / 'state.db').stat().st_size == 0
        assert not (home / 'aurora-coordination.db').exists()
    finally:
        backend.close()


@pytest.mark.parametrize('override', ['0', 'false', 'off', ''])
def test_explicit_process_nonprimary_keeps_legacy_opt_out(tmp_path, monkeypatch, override):
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    (tmp_path / 'aurora-cp.env').write_text('HERMES_AURORA_PRIMARY=1\n')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', override)
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    transport = ReceiptTransport(None)
    backend = AuroraBackend(transport=transport)
    try:
        scope = ProfileScope(profile_dir=tmp_path, name='default')
        store = backend.open(scope)
        with pytest.raises(CapabilityUnsupported):
            store.bindings.receipt('logical')
        assert backend.coordination_owner(scope) is None
        assert transport.calls == []
    finally:
        backend.close()


def test_profile_nonprimary_does_not_inherit_root_primary(tmp_path, monkeypatch):
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    (tmp_path / 'aurora-cp.env').write_text('HERMES_AURORA_PRIMARY=1\n')
    home = tmp_path / 'profiles' / 'coder'
    home.mkdir(parents=True)
    (home / 'aurora-cp.env').write_text('HERMES_AURORA_PRIMARY=0\n')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.delenv('HERMES_AURORA_PRIMARY', raising=False)
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '0')
    backend = AuroraBackend(transport=ReceiptTransport(None))
    try:
        scope = ProfileScope(profile_dir=home, name='coder')
        with pytest.raises(CapabilityUnsupported):
            backend.open(scope).bindings.receipt('logical')
        assert backend.coordination_owner(scope) is None
    finally:
        backend.close()


@pytest.mark.parametrize('reason', ['owner_mismatch', 'storage_unavailable'])
def test_primary_cp_refusal_never_retries_or_selects_local(tmp_path, monkeypatch, reason):
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    (tmp_path / 'state.db').touch()
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    monkeypatch.delenv('HERMES_AURORA_PHYSICAL_OWNER', raising=False)
    failure = AuthorityRefusal(reason)
    transport = ReceiptTransport(failure)
    backend = AuroraBackend(transport=transport)
    assert not hasattr(backend, 'local')
    try:
        store = backend.open(ProfileScope(profile_dir=tmp_path, name='default'))
        with pytest.raises(AuthorityRefusal) as raised:
            store.bindings.receipt('logical')
        assert raised.value is failure
        assert len(transport.calls) == 1
        assert transport.calls[0][1] == '/v1/state/session-receipts/logical'
        assert (tmp_path / 'state.db').stat().st_size == 0
    finally:
        backend.close()


def test_unset_primary_binds_control_state_repositories(tmp_path, monkeypatch):
    """Ephemeral worker workspaces scrub HERMES_AURORA_PRIMARY; unset must still bind control state."""
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    (tmp_path / 'aurora-cp.env').write_text('HERMES_AURORA_CP_URL=http://127.0.0.1:8780\n')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.delenv('HERMES_AURORA_PRIMARY', raising=False)
    monkeypatch.delenv('HERMES_AURORA_PHYSICAL_OWNER', raising=False)
    transport = ReceiptTransport(json.dumps(receipt()))
    backend = AuroraBackend(transport=transport)
    try:
        store = backend.open(ProfileScope(profile_dir=tmp_path, name='default'))
        for name in ('bindings', 'coordination', 'routing', 'worker_executions'):
            assert not type(getattr(store, name)).__name__.startswith('Unsupported_'), name
        assert callable(getattr(store.bindings, 'reserve', None))
        saved = store.bindings.receipt('logical')
        assert saved.session_id == 'logical'
        assert transport.calls == [
            ('GET', '/v1/state/session-receipts/logical', {
                'install_id': 'a' * 32, 'profile_home': str(tmp_path.resolve()),
            }),
        ]
    finally:
        backend.close()


def test_unset_primary_disposable_home_without_install_id_opens_cleanly(tmp_path, monkeypatch):
    """Disposable homes (no install_id) with unset HERMES_AURORA_PRIMARY must not crash on open."""
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.delenv('HERMES_AURORA_PRIMARY', raising=False)
    monkeypatch.delenv('HERMES_AURORA_PHYSICAL_OWNER', raising=False)
    transport = ReceiptTransport(None)
    backend = AuroraBackend(transport=transport)
    try:
        store = backend.open(ProfileScope(profile_dir=tmp_path, name='default'))
        assert store.runtime._ctx.runtime_scope is None
        with pytest.raises(CapabilityUnsupported):
            store.bindings.receipt('logical')
        assert transport.calls == []
    finally:
        backend.close()
