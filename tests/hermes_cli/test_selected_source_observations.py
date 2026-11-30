"""Actual selected-source consumers: retained outcomes, never source/loaded closure."""
import hashlib
import marshal
import os
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import config_backend, runtime_evidence, selection_observations as selection


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    registry = selection.Registry()
    monkeypatch.setattr(selection, '_registry', registry)
    return registry


def test_real_config_selection_is_retained_without_reacquisition(monkeypatch):
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', lambda: None)
    monkeypatch.setenv(config_backend.BACKEND_ENV, ' file ')
    backend = config_backend.get_config_backend()
    assert backend is config_backend._FILE_BACKEND
    def forbidden(*args, **kwargs):
        pytest.fail('snapshot reacquired config')
    monkeypatch.setattr(config_backend, 'get_config_backend', forbidden)
    data = runtime_evidence.runtime_evidence()
    selected = data['selection']
    assert selected['pid'] == data['process']['pid'] == os.getpid()
    row = next(row for row in selected['sites'] if row['site'] == 'config_backend')
    assert row['outcomes']['file_selected'] >= 1
    assert not selected['full_provenance']
    assert selected['source_bytes_coverage'] == 'unobserved'
    assert selected['loaded_closure'] == 'unobserved'


def test_calling_code_fingerprint_not_function_name_or_disk(monkeypatch):
    # A later name replacement must not rewrite a previously retained identity.
    code = config_backend.get_config_backend.__code__
    expected = hashlib.sha256(marshal.dumps(code, 2)).hexdigest()
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', lambda: None)
    monkeypatch.setenv(config_backend.BACKEND_ENV, 'file')
    config_backend.get_config_backend()
    monkeypatch.setattr(config_backend, 'get_config_backend', lambda: None)
    selected = runtime_evidence.runtime_evidence()['selection']
    row = next(row for row in selected['sites'] if row['site'] == 'config_backend')
    assert row['caller_code_sha256'] == expected
    assert row['contract'] == 'config_backend_selection_return:v1'


@pytest.mark.parametrize('kind,outcome', [('', 'file_selected'), (' FiLe ', 'file_selected'),
                                         ('private-token-backend', 'other_selected')])
def test_backend_single_input_and_exact_return(kind, outcome, monkeypatch, registry):
    reads, effects = [], []
    class Env:
        def get(self, key, default):
            reads.append((key, default))
            return kind
    backend = object()
    def select(value):
        effects.append(value)
        return backend
    monkeypatch.setattr(config_backend, 'os', SimpleNamespace(environ=Env()))
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', lambda: None)
    monkeypatch.setattr(config_backend, '_backend_for', select)
    assert config_backend.get_config_backend() is backend
    assert reads == [(config_backend.BACKEND_ENV, '')]
    assert effects == [kind.strip().lower() or 'file']
    data = registry.snapshot()
    row = next(row for row in data['sites'] if row['site'] == 'config_backend')
    assert row['outcomes'][outcome] == 1
    assert 'private-token' not in json.dumps(data)


@pytest.mark.parametrize('stage', ['bootstrap', 'selection'])
def test_original_errors_are_not_observer_errors(stage, monkeypatch, registry):
    error = config_backend.ConfigBackendUnavailable('private-token')
    def fail(*args):
        raise error
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', fail if stage == 'bootstrap' else lambda: None)
    if stage == 'selection':
        monkeypatch.setattr(config_backend, '_backend_for', fail)
    with pytest.raises(config_backend.ConfigBackendUnavailable) as caught:
        config_backend.get_config_backend()
    assert caught.value is error
    row = next(row for row in registry.snapshot()['sites'] if row['site'] == 'config_backend')
    assert not any(row['outcomes'].values())


@pytest.mark.parametrize('failure', ['frame', 'digest', 'mutation', 'record'])
def test_observer_failure_preserves_backend_and_latches_loss(failure, monkeypatch, registry):
    class PrivateError(Exception):
        def __str__(self):
            raise AssertionError('formatted private observer error')
    def fail(*args, **kwargs):
        raise PrivateError()
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', lambda: None)
    monkeypatch.setenv(config_backend.BACKEND_ENV, 'file')
    if failure == 'frame':
        monkeypatch.setattr(selection, 'sys', SimpleNamespace(_getframe=fail))
    elif failure == 'digest':
        monkeypatch.setattr(selection.marshal, 'dumps', fail)
    elif failure == 'record':
        monkeypatch.setattr(registry, '_record', fail)
    else:
        class Partial(dict):
            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                fail()
        registry._rows['config_backend']['outcomes'] = Partial(file_selected=0, other_selected=0)
    assert config_backend.get_config_backend() is config_backend._FILE_BACKEND
    # Restore telemetry capabilities without resetting its sticky loss.
    monkeypatch.undo()
    assert registry.snapshot()['reason'] == 'event_loss'
    assert not registry._lock.locked()


def test_loss_is_visible_before_writer_unlock(monkeypatch, registry):
    released, resume = threading.Event(), threading.Event()
    real_lock = registry._lock
    class Lock:
        def acquire(self, **kwargs):
            return real_lock.acquire(**kwargs)
        def release(self):
            real_lock.release()
            if threading.current_thread() is writer:
                released.set()
                assert resume.wait(10)
    class Partial(dict):
        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            raise MemoryError('private')
    registry._lock = Lock()
    registry._rows['config_backend']['outcomes'] = Partial(file_selected=0, other_selected=0)
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', lambda: None)
    monkeypatch.setenv(config_backend.BACKEND_ENV, 'file')
    results = []
    writer = threading.Thread(target=lambda: results.append(config_backend.get_config_backend()))
    writer.start()
    try:
        assert released.wait(10)
        assert registry.snapshot()['reason'] == 'event_loss'
    finally:
        resume.set()
        writer.join(10)
    assert not writer.is_alive()
    assert results == [config_backend._FILE_BACKEND]


def test_busy_snapshot_is_not_loss_but_dropped_writer_is(monkeypatch, registry):
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', lambda: None)
    monkeypatch.setenv(config_backend.BACKEND_ENV, 'file')
    with registry._lock:
        assert registry.snapshot()['reason'] == 'busy'
    assert registry.snapshot()['state'] == 'observed'
    with registry._lock:
        assert config_backend.get_config_backend() is config_backend._FILE_BACKEND
    assert registry.snapshot()['reason'] == 'event_loss'


def test_inherited_registry_never_takes_lock(monkeypatch, registry):
    monkeypatch.setattr(registry, '_pid', -1)
    class Never:
        def acquire(self, **kwargs):
            pytest.fail('inherited lock acquired')
    registry._lock = Never()
    selection.record('config_backend', 'file_selected')
    assert registry.snapshot()['reason'] == 'inherited'


def test_nonconsumer_cannot_supply_code_digest(registry):
    selection.record('config_backend', 'file_selected')
    row = registry.snapshot()['sites'][1]
    assert row['caller_code_sha256'] is None
    assert registry.snapshot()['reason'] == 'event_loss'


def test_real_launch_construction_has_no_launch_claim(tmp_path, registry):
    from hermes_cli import _launchers
    command = _launchers.runtime_command(tmp_path, ['private-argument'], python='/private/python', code='private-code')
    assert command[:3] == ['/private/python', '-I', '-c']
    assert command[-1] == 'private-argument'
    data = registry.snapshot()
    row = next(row for row in data['sites'] if row['site'] == 'launch_command')
    assert row['outcomes'] == {'constructed': 1}
    assert 'private-' not in json.dumps(data)
    assert data['publication_coverage'] == 'unobserved'


def test_authenticated_no_store_snapshot_retains_boot_binding(monkeypatch, registry):
    from fastapi.testclient import TestClient
    from hermes_cli import web_server as ws
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', lambda: None)
    monkeypatch.setenv(config_backend.BACKEND_ENV, 'file')
    config_backend.get_config_backend()
    def forbidden(*args, **kwargs):
        pytest.fail('GET reacquired selection')
    monkeypatch.setattr(config_backend, 'get_config_backend', forbidden)
    client = TestClient(ws.app)
    assert client.get('/api/runtime/evidence').status_code == 401
    client.headers[ws._SESSION_HEADER_NAME] = ws._SESSION_TOKEN
    response = client.get('/api/runtime/evidence')
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    data = response.json()
    assert data['selection']['pid'] == data['process']['pid'] == os.getpid()
    assert data['selection'] == registry.snapshot()
    assert client.get('/api/runtime/evidence').json()['process'] == data['process']
    registry._loss = True
    assert client.get('/api/runtime/evidence').json()['selection']['reason'] == 'event_loss'


@pytest.mark.parametrize('deferred', [False, True])
@pytest.mark.parametrize('observer_fails', [False, True])
def test_actual_import_and_route_helper_keep_effects(tmp_path, monkeypatch, registry, deferred, observer_fails):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hermes_cli import web_server_dashboard as dashboard
    import sys
    path = tmp_path / 'api.py'
    path.write_text("from fastapi import APIRouter\nrouter = APIRouter()\n"
                    "@router.get('/ping')\ndef ping(): return {'pong': True}\n")
    plugin = {'name': 'selected-private-probe', 'source': 'bundled', '_dir': str(tmp_path), '_api_file': path.name}
    monkeypatch.setattr(dashboard, '_plugin_api_mount_skip_reason', lambda *args: None)
    app = FastAPI()
    staged = [] if deferred else None
    if observer_fails:
        def fail(*args):
            raise MemoryError('private observer')
        monkeypatch.setattr(registry, '_record', fail)
    try:
        assert dashboard._mount_one_plugin_api(app, plugin, set(), set(), deferred_routes=staged)
        response = TestClient(app).get('/api/plugins/selected-private-probe/ping')
        assert response.status_code == (404 if deferred else 200)
        if deferred:
            assert len(staged) == 1
            assert staged[0][0] == path
        else:
            assert response.json() == {'pong': True}
        data = registry.snapshot()
        if observer_fails:
            assert data['reason'] == 'event_loss'
        else:
            row = next(row for row in data['sites'] if row['site'] == 'plugin_api')
            assert row['outcomes']['import_returned'] == 1
            assert row['outcomes']['routes_staged' if deferred else 'route_helper_returned'] == 1
            assert row['caller_code_sha256'] == hashlib.sha256(
                marshal.dumps(dashboard._mount_one_plugin_api.__code__, 2)).hexdigest()
        assert 'selected-private-probe' not in json.dumps(data)
        assert str(tmp_path) not in json.dumps(data)
        assert data['publication_coverage'] == 'unobserved'
    finally:
        sys.modules.pop('hermes_dashboard_plugin_selected-private-probe', None)


def test_host_forward_is_not_an_import_or_route_publication(monkeypatch, registry):
    from fastapi import FastAPI
    from hermes_cli import web_server_dashboard as dashboard, plugin_isolation
    calls = []
    monkeypatch.setattr(dashboard, '_plugin_api_mount_skip_reason', lambda *args: None)
    monkeypatch.setattr(dashboard, '_mount_hosted_plugin_api', lambda *args: calls.append(True))
    monkeypatch.setattr(plugin_isolation, 'isolation_mode', lambda: plugin_isolation.ISOLATION_HOST)
    plugin = {'name': 'private-host', 'source': 'user', '_api_file': 'private-api.py'}
    assert dashboard._mount_one_plugin_api(FastAPI(), plugin, set(), set())
    assert calls == [True]
    row = next(row for row in registry.snapshot()['sites'] if row['site'] == 'plugin_api')
    assert row['outcomes'] == {'host_forward_returned': 1, 'import_returned': 0,
                               'routes_staged': 0, 'route_helper_returned': 0}


def test_router_failure_retains_only_completed_import(tmp_path, monkeypatch, registry):
    from fastapi import FastAPI
    from hermes_cli import web_server_dashboard as dashboard, plugin_isolation
    from tests.hermes_cli import test_fact_plugin_mount as fixtures
    effects = []
    app = FastAPI()
    (tmp_path / 'api.py').touch()
    monkeypatch.setattr(dashboard, '_plugin_api_mount_skip_reason', lambda *args: None)
    monkeypatch.setattr(plugin_isolation, 'import_user_code', lambda *args: fixtures.module(effects))
    def fail(*args, **kwargs):
        raise ValueError('original router failure')
    monkeypatch.setattr(app, 'include_router', fail)
    plugin = {'name': 'probe', 'source': 'bundled', '_dir': str(tmp_path), '_api_file': 'api.py'}
    assert not dashboard._mount_one_plugin_api(app, plugin, set(), set())
    assert effects == ['legacy', 'close']
    row = next(row for row in registry.snapshot()['sites'] if row['site'] == 'plugin_api')
    assert row['outcomes']['import_returned'] == 1
    assert row['outcomes']['route_helper_returned'] == 0


@pytest.mark.parametrize('boundary', ['counter', 'code_size', 'changed_code', 'unknown_outcome', 'unsupported'])
def test_bounds_and_unknowns_cannot_be_observed_success(boundary, monkeypatch, registry):
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', lambda: None)
    monkeypatch.setenv(config_backend.BACKEND_ENV, 'file')
    config_backend.get_config_backend()
    def oversized():
        registry._codes.clear()
        monkeypatch.setattr(selection, 'MAX_CODE_BYTES', 1)
    actions = {
        'counter': lambda: registry._rows['config_backend']['outcomes'].__setitem__('file_selected', selection.MAX_COUNT),
        'code_size': oversized,
        'changed_code': lambda: registry._codes.__setitem__('config_backend', (lambda: None).__code__),
        'unknown_outcome': lambda: registry._record('config_backend', 'private-outcome', config_backend.get_config_backend.__code__),
        'unsupported': lambda: monkeypatch.setattr(selection, '_supported', lambda: False),
    }
    actions[boundary]()
    assert config_backend.get_config_backend() is config_backend._FILE_BACKEND
    data = registry.snapshot()
    assert data['state'] in ('invalid', 'unavailable')
    assert data['reason'] == ('unsupported_runtime' if boundary == 'unsupported' else 'event_loss')
    assert 'private-outcome' not in json.dumps(data)


def test_digest_is_cached_and_snapshot_is_detached(monkeypatch, registry):
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', lambda: None)
    monkeypatch.setenv(config_backend.BACKEND_ENV, 'file')
    config_backend.get_config_backend()
    def forbidden(*args):
        pytest.fail('retained consumer code unnecessarily remarshalled')
    monkeypatch.setattr(selection.marshal, 'dumps', forbidden)
    config_backend.get_config_backend()
    data = registry.snapshot()
    row = next(row for row in data['sites'] if row['site'] == 'config_backend')
    assert row['outcomes']['file_selected'] == 2
    row['outcomes']['file_selected'] = 99
    row['caller_code_sha256'] = 'mutated'
    again = next(row for row in registry.snapshot()['sites'] if row['site'] == 'config_backend')
    assert again['outcomes']['file_selected'] == 2
    assert again['caller_code_sha256'] != 'mutated'


def test_latched_loss_never_accepts_favorable_retry(monkeypatch, registry):
    monkeypatch.setattr(config_backend, '_ensure_bootstrap_env', lambda: None)
    monkeypatch.setenv(config_backend.BACKEND_ENV, 'file')
    config_backend.get_config_backend()
    before = registry.snapshot()['sites']
    registry._loss = True
    assert config_backend.get_config_backend() is config_backend._FILE_BACKEND
    assert registry.snapshot()['sites'] == before
    assert registry.snapshot()['reason'] == 'event_loss'


@pytest.mark.parametrize('relative', ['hermes_cli/selection_observations.py',
                                      'hermes_cli/startup_observations.py'])
def test_launcher_observers_are_checked_before_update(tmp_path, relative):
    from hermes_cli import update_cmd_commit
    root = Path(selection.__file__).resolve().parents[1]
    manifest = (root / 'pyproject.toml').read_bytes()
    declared, required = update_cmd_commit.startup_files(manifest, ())
    assert required and relative in declared
    (tmp_path / 'pyproject.toml').write_bytes(manifest)
    for name in declared:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('ok = 1\n')
    assert update_cmd_commit.tree_syntax_error(tmp_path, ()) is None
    (tmp_path / relative).write_text('def broken(:\n')
    refused = update_cmd_commit.tree_syntax_error(tmp_path, ())
    assert refused is not None and refused[0] == relative


def test_declined_import_retains_no_success(tmp_path, monkeypatch, registry):
    from fastapi import FastAPI
    from hermes_cli import web_server_dashboard as dashboard, plugin_isolation
    app = FastAPI()
    before = list(app.router.routes)
    path = tmp_path / 'api.py'
    path.touch()
    calls = []
    def decline(*args):
        calls.append(args)
    monkeypatch.setattr(dashboard, '_plugin_api_mount_skip_reason', lambda *args: None)
    monkeypatch.setattr(plugin_isolation, 'import_user_code', decline)
    plugin = {'name': 'probe', 'source': 'bundled', '_dir': str(tmp_path), '_api_file': 'api.py'}
    assert dashboard._mount_one_plugin_api(app, plugin, set(), set()) is False
    assert calls == [(path, 'hermes_dashboard_plugin_probe')]
    assert app.router.routes == before
    data = registry.snapshot()
    assert data['state'] == 'observed'
    row = next(row for row in data['sites'] if row['site'] == 'plugin_api')
    assert row['outcomes'] == {'host_forward_returned': 0, 'import_returned': 0,
                               'routes_staged': 0, 'route_helper_returned': 0}
    assert row['caller_code_sha256'] is None


def test_host_forward_failure_retains_no_success(monkeypatch, registry):
    from fastapi import FastAPI
    from hermes_cli import web_server_dashboard as dashboard, plugin_isolation
    app = FastAPI()
    before = list(app.router.routes)
    error = ValueError('original hosted mount failure')
    calls = []
    def fail(*args):
        calls.append(args)
        raise error
    monkeypatch.setattr(dashboard, '_plugin_api_mount_skip_reason', lambda *args: None)
    monkeypatch.setattr(dashboard, '_mount_hosted_plugin_api', fail)
    monkeypatch.setattr(plugin_isolation, 'isolation_mode', lambda: plugin_isolation.ISOLATION_HOST)
    plugin = {'name': 'private-host', 'source': 'user', '_api_file': 'private-api.py'}
    with pytest.raises(ValueError) as caught:
        dashboard._mount_one_plugin_api(app, plugin, set(), set())
    assert caught.value is error
    assert calls == [(app, plugin, 'private-api.py')]
    assert app.router.routes == before
    data = registry.snapshot()
    assert data['state'] == 'observed'
    row = next(row for row in data['sites'] if row['site'] == 'plugin_api')
    assert row['outcomes'] == {'host_forward_returned': 0, 'import_returned': 0,
                               'routes_staged': 0, 'route_helper_returned': 0}
    assert row['caller_code_sha256'] is None


def test_launch_result_survives_observer_exception(tmp_path, monkeypatch, registry):
    from hermes_cli import _launchers
    expected = _launchers.runtime_command(tmp_path, ['arg'], python='/fixture/python')
    def fail(*args):
        raise MemoryError('private observer')
    monkeypatch.setattr(registry, '_record', fail)
    assert _launchers.runtime_command(tmp_path, ['arg'], python='/fixture/python') == expected
    assert registry.snapshot()['reason'] == 'event_loss'
