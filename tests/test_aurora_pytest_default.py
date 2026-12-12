"""The shared pytest persistence default uses Aurora without a local database."""
import pytest
import persistence_assembly

from persistence import ProfileScope
from persistence.aurora import AuroraTransport
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId
from persistence_assembly import close_all_stores, close_stores_under, open_persistence, store_location


def test_default_is_aurora(tmp_path):
    scope = ProfileScope(profile_dir=tmp_path / "fresh", name="default")
    with open_persistence(scope, eager=True) as store:
        assert store.capabilities.remote
        assert not store.capabilities.physical_admin
        sid = SessionId("round-trip")
        store.sessions.create(NewSession(sid, source="cli", model="test-model"))
        assert store.sessions.get(sid).model == "test-model"
    assert store_location(scope) is None
    assert not list(tmp_path.rglob("*.db"))


def test_default_peer_is_isolated(aurora_test_peer):
    assert aurora_test_peer.sessions == {}
    aurora_test_peer.sessions["local-to-this-test"] = {}


def test_next_test_has_fresh_peer(aurora_test_peer):
    assert aurora_test_peer.sessions == {}

def test_shutdown_closes_default_aurora(tmp_path):
    handle = open_persistence(ProfileScope(profile_dir=tmp_path / 'one', name='default'), eager=True)
    try:
        count = close_all_stores()
        assert count >= 1, 'shutdown ignored live default Aurora store'
        with pytest.raises(Exception):
            handle.ready()
    finally:
        handle.close()


def test_profile_delete_closes_default_aurora(tmp_path):
    home = tmp_path / 'one'
    handle = open_persistence(ProfileScope(profile_dir=home, name='default'), eager=True)
    try:
        assert close_stores_under(home) >= 1, 'profile deletion ignored live default Aurora store'
    finally:
        handle.close()


def test_explicit_env_file_uses_real_transport(tmp_path, monkeypatch):
    from hermes_cli.control_plane import configured_url
    home = tmp_path / 'configured'
    home.mkdir()
    (home / 'aurora-cp.env').write_text('HERMES_AURORA_CP_URL=http://127.0.0.1:19873\n')
    monkeypatch.setenv('HERMES_HOME', str(home))
    assert configured_url(read_file=True) == 'http://127.0.0.1:19873'
    handle = open_persistence(ProfileScope(profile_dir=home, name='default'))
    try:
        backend = handle._bound_store()._backend
        assert backend.transport._client is None, 'explicit file-configured transport replaced by in-memory peer'
    finally:
        handle.close()


def test_explicit_backend_transport_injection_preserved(tmp_path, monkeypatch):
    import persistence.aurora._backend as module
    from persistence.aurora import AuroraTransport
    home = tmp_path / 'explicit'
    home.mkdir()
    (home / 'config.yaml').write_text('persistence:\n  provider: aurora\n')
    class Sentinel:
        pass
    client = Sentinel()
    monkeypatch.setattr(module, 'AuroraTransport', lambda: AuroraTransport(client))
    handle = open_persistence(ProfileScope(profile_dir=home, name='default'))
    try:
        assert handle._bound_store()._backend.transport._client is client, 'explicit backend transport injection was bypassed'
    finally:
        handle.close()


def test_readonly_refusal(tmp_path):
    from persistence_assembly import open_persistence_reader
    with open_persistence_reader(tmp_path / 'fresh') as handle:
        with pytest.raises(Exception):
            handle.sessions.create(NewSession(SessionId('no-write'), source='cli'))


def test_unknown_route_refuses(aurora_test_peer):
    from tests._fixtures.aurora_backend import InMemoryClient
    from hermes_cli.control_plane import ControlPlaneError
    client = InMemoryClient(aurora_test_peer)
    try:
        with pytest.raises(ControlPlaneError):
            client.request('POST', '/unknown')
    finally:
        client.close()

def test_default_health_is_memory(tmp_path):
    from persistence_assembly import open_persistence, storage_health, store_exists
    from persistence import ProfileScope
    scope = ProfileScope(tmp_path / 'memory', 'default')
    with open_persistence(scope, eager=True) as handle:
        assert handle.health.probe(fresh=True).status == 'ok'
        result = storage_health(scope).probe(fresh=True)
        print('HEALTH_RESULT', result)
        assert result.status == 'ok'
        assert store_exists(scope)


def test_explicit_base_url_not_replaced(tmp_path, monkeypatch):
    from persistence.aurora import AuroraTransport
    import persistence.aurora._backend as backend
    import persistence_assembly as assembly
    from persistence import ProfileScope
    injected = AuroraTransport(base_url='http://127.0.0.1:4', timeout=0.1)
    monkeypatch.setattr(backend, 'AuroraTransport', lambda: injected)
    with assembly.open_persistence(ProfileScope(tmp_path / 'explicit', 'default')) as handle:
        actual = handle._bound_store()._backend.transport
        assert actual is injected, 'explicit base_url/timeout transport was replaced'

def test_preserved_transports(monkeypatch):
    from hermes_cli import control_plane as cp
    calls = []
    class Client:
        def __init__(self, url, **kw):
            calls.append((url, kw))
    monkeypatch.setattr(cp, 'ControlPlaneClient', Client)
    sentinel = object()
    assert AuroraTransport(sentinel)._get_client() is sentinel
    assert isinstance(AuroraTransport(base_url='http://127.0.0.1:1234')._get_client(), Client)
    assert isinstance(AuroraTransport(timeout=.125)._get_client(), Client)
    assert calls[-1][1]['timeout'] == .125
    for mode in ('env', 'config', 'envfile'):
        with pytest.MonkeyPatch.context() as mp:
            if mode == 'env':
                mp.setenv('HERMES_AURORA_CP_URL', 'http://127.0.0.1:1235')
            elif mode == 'config':
                mp.setattr(cp, '_section', lambda config: {'url': 'http://127.0.0.1:1235'})
            else:
                mp.setattr(cp.aurora_env, 'resolve_cp_url', lambda *args, **kw: 'http://127.0.0.1:1235' if kw.get('read_file') else '')
            assert isinstance(AuroraTransport()._get_client(), Client)
            assert calls[-1][0] == 'http://127.0.0.1:1235'


def test_default_health_does_not_prime_explicit_health(tmp_path, monkeypatch, aurora_test_peer):
    from persistence.aurora import _backend as backend
    from hermes_cli import control_plane as cp
    backend._PROBE_OK_CACHE.clear()
    scope = ProfileScope(tmp_path / 'profile', 'default')
    with persistence_assembly.open_persistence(scope, eager=True):
        pass
    calls = []
    class Client:
        def __init__(self, *a, **kw): pass
        def request(self, *a, **kw):
            calls.append(a)
            raise cp.ControlPlaneError('offline', status=503)
    monkeypatch.setattr(cp, 'ControlPlaneClient', Client)
    explicit = AuroraTransport(base_url='http://127.0.0.1:8780')
    health = backend.AuroraStorageHealth(scope, explicit)
    result = health.probe()
    assert result.status == 'degraded', (result, calls, backend._PROBE_OK_CACHE)


def test_teardown_owned_client_and_shared_stores(tmp_path):
    from persistence.aurora import _backend as backend
    backend._PROBE_OK_CACHE.clear()
    from tests._fixtures.aurora_backend import in_memory_aurora
    from persistence.core.errors import StoreUnavailable
    with pytest.MonkeyPatch.context() as mp:
        with in_memory_aurora(mp):
            h = persistence_assembly.open_persistence(ProfileScope(tmp_path / 'close', 'default'), eager=True)
            t = h._bound_store()._backend.transport
            client = t._client
        assert client.client.is_closed
        assert t._closed
        assert not persistence_assembly._shared
        with pytest.raises(StoreUnavailable):
            t._get_client()
        h.close()

@pytest.mark.parametrize("scoped", [False, True])
def test_cleanup_removes_lazy_shared_handles(tmp_path, scoped):
    import persistence_assembly as assembly

    scope = ProfileScope(tmp_path / "lazy", "default")
    handle = assembly.open_persistence(scope)
    try:
        assert assembly._shared[scope.hermes_home_key][0] is None
        if scoped:
            assembly.close_stores_under(tmp_path)
        else:
            assembly.close_all_stores()
        assert scope.hermes_home_key not in assembly._shared
    finally:
        handle.close()
