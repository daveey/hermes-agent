"""Trusted dashboard mount owns startup and shutdown, not imports. [daveey]"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from hermes_cli import web_server_dashboard as dashboard


def module(events):
    from fastapi import APIRouter
    router = APIRouter()
    router.add_api_route('/ping', lambda: 'pong')
    class Handle:
        def close(self):
            events.append('close')
    return SimpleNamespace(router=router, start_legacy=lambda: (events.append('legacy'), Handle())[1],
                           bind_facts=lambda ctx, **kw: (events.append((ctx, kw)), Handle())[1])


def mount(monkeypatch, tmp_path, app, mod, *, enabled=True):
    from hermes_cli import plugin_isolation
    path = tmp_path / 'plugin_api.py'
    path.touch()
    plugin = {'name': 'mountprobe', 'source': 'bundled', '_dir': str(tmp_path), '_api_file': path.name}
    monkeypatch.setattr(plugin_isolation, 'import_user_code', lambda *args: mod)
    monkeypatch.setattr(dashboard, '_plugin_api_mount_skip_reason', lambda *args: None if enabled else 'disabled')
    return dashboard._mount_one_plugin_api(app, plugin, set(), set())


def test_legacy_start_and_shutdown_are_mount_owned(monkeypatch, tmp_path):
    events, app = [], FastAPI()
    mod = module(events)
    import asyncio
    from hermes_cli.fact_plugin_mount import lifespan

    async def running():
        async with lifespan(app):
            assert mount(monkeypatch, tmp_path, app, mod)
            assert events == ['legacy']
            assert mount(monkeypatch, tmp_path, app, mod) is False
    asyncio.run(running())
    assert events == ['legacy', 'close']


def test_trust_rejection_never_starts_lifecycle(monkeypatch, tmp_path):
    events = []
    assert not mount(monkeypatch, tmp_path, FastAPI(), module(events), enabled=False)
    assert not events


def test_explicit_binding_uses_exact_api_identity_and_preserves_context(monkeypatch, tmp_path):
    from hermes_cli.fact_plugin_mount import lifecycles
    events, app = [], FastAPI()
    ctx = SimpleNamespace(facts=object())
    lifecycles(app).authorize(tmp_path / 'plugin_api.py', ctx, {'provider': 'memory-only'})
    assert mount(monkeypatch, tmp_path, app, module(events))
    assert events == [(ctx, {'provider': 'memory-only'})]


def test_failed_route_mount_closes_handle_and_does_not_retain_success(monkeypatch, tmp_path):
    events, app = [], FastAPI()
    monkeypatch.setattr(app, 'include_router', lambda *args, **kwargs: (_ for _ in ()).throw(ValueError('bad router')))
    assert not mount(monkeypatch, tmp_path, app, module(events))
    assert events == ['legacy', 'close']


def test_partial_route_mount_is_rolled_back_before_retry(monkeypatch, tmp_path):
    events, app = [], FastAPI()
    original = tuple(app.router.routes)
    real_include = app.include_router

    def partial(*args, **kwargs):
        real_include(*args, **kwargs)
        raise ValueError('failed after route append')

    monkeypatch.setattr(app, 'include_router', partial)
    assert not mount(monkeypatch, tmp_path, app, module(events))
    assert tuple(app.router.routes) == original
    monkeypatch.setattr(app, 'include_router', real_include)
    assert mount(monkeypatch, tmp_path, app, module(events))
    assert events == ['legacy', 'close', 'legacy']


def test_reentry_refuses_before_serving_closed_bindings(tmp_path):
    import asyncio
    from hermes_cli.fact_plugin_mount import lifecycles, lifespan
    app = FastAPI()
    lifecycles(app).authorize(tmp_path / 'plugin_api.py', object(), {})

    async def running():
        async with lifespan(app):
            pass
        with pytest.raises(RuntimeError, match='closed'):
            async with lifespan(app):
                pytest.fail('closed app served')
    asyncio.run(running())


def test_failed_close_retains_custody_and_blocks_replacement(tmp_path):
    from hermes_cli.fact_plugin_mount import lifecycles
    app, events = FastAPI(), []
    registry = lifecycles(app)
    path = tmp_path / 'plugin_api.py'
    class Handle:
        failed = True
        def close(self):
            events.append('close')
            if self.failed:
                raise TimeoutError('not joined')
    handle = Handle()
    mod = SimpleNamespace(start_legacy=lambda: handle)
    registry.start(path, mod)
    with pytest.raises(TimeoutError):
        registry.stop(path)
    with pytest.raises(RuntimeError, match='custody'):
        registry.start(path, mod)
    handle.failed = False
    registry.stop(path)
    registry.start(path, mod)
    registry.close()
    assert events == ['close', 'close', 'close']


def test_legacy_only_app_reentry_restarts_mounted_lifecycles(tmp_path):
    from fastapi.testclient import TestClient
    from hermes_cli.fact_plugin_mount import include_router, lifespan
    events = []
    app = FastAPI(lifespan=lifespan)
    include_router(app, module(events), tmp_path / 'plugin_api.py')
    for _ in range(2):
        with TestClient(app) as client:
            assert client.get('/ping').status_code == 200
    assert events == ['legacy', 'close', 'legacy', 'close']


def test_failed_drain_cannot_be_restarted_by_reentry(tmp_path):
    import asyncio
    from hermes_cli.fact_plugin_mount import lifecycles, lifespan
    app = FastAPI()
    started = []
    class Handle:
        def close(self):
            raise TimeoutError('not joined')
    registry = lifecycles(app)
    registry.start(tmp_path / 'plugin_api.py', SimpleNamespace(
        start_legacy=lambda: (started.append(True), Handle())[1]))
    async def run():
        with pytest.raises(ExceptionGroup):
            async with lifespan(app):
                pass
        with pytest.raises(RuntimeError, match='custody'):
            async with lifespan(app):
                pytest.fail('failed drain served')
    asyncio.run(run())
    assert started == [True]


def test_eager_broken_router_lifespan_isolates_plugin_and_keeps_dashboard_healthy(monkeypatch, tmp_path, caplog):
    from contextlib import asynccontextmanager
    import sys
    import threading
    from fastapi import APIRouter, Request
    from fastapi.testclient import TestClient
    from hermes_cli import fact_plugin_mount, plugin_isolation, plugins_cmd

    events = []
    loop_thread = None

    @asynccontextmanager
    async def broken_lifespan(target_app):
        nonlocal loop_thread
        loop_thread = threading.get_ident()
        events.append('broken:enter')
        raise ModuleNotFoundError("No module named 'psycopg'")
        yield

    @asynccontextmanager
    async def non_mapping_lifespan(target_app):
        events.append('bad_state:enter')
        try:
            yield 123
        finally:
            events.append('bad_state:exit')

    @asynccontextmanager
    async def good_lifespan(target_app):
        events.append('good:enter')
        yield {'good_flag': 42}
        events.append('good:exit')

    broken_router = APIRouter(lifespan=broken_lifespan)
    broken_router.add_api_route('/ping', lambda: {'broken': True})

    bad_state_router = APIRouter(lifespan=non_mapping_lifespan)
    bad_state_router.add_api_route('/ping', lambda: {'bad_state': True})

    def read_state(request: Request):
        return {'flag': getattr(request.state, 'good_flag', None)}

    good_router = APIRouter(lifespan=good_lifespan)
    good_router.add_api_route('/state', read_state)

    class BrokenHandle:
        def close(self):
            events.append(
                'broken:close-off-loop'
                if loop_thread is not None and threading.get_ident() != loop_thread
                else 'broken:close-on-loop'
            )

    modules = {
        'broken': SimpleNamespace(
            router=broken_router,
            start_legacy=lambda: (events.append('broken:start'), BrokenHandle())[1],
        ),
        'bad_state': SimpleNamespace(router=bad_state_router),
        'good': SimpleNamespace(router=good_router),
    }

    app = FastAPI(lifespan=fact_plugin_mount.lifespan)
    app.add_api_route('/api/health', lambda: {'status': 'ok'})
    monkeypatch.setitem(
        sys.modules,
        'hermes_cli.web_server',
        SimpleNamespace(
            app=app,
            _get_dashboard_plugins=lambda **kw: (_ for _ in ()).throw(AssertionError('must not rescan refused plugin')),
        ),
    )
    monkeypatch.setattr(plugins_cmd, '_get_enabled_set', lambda: set(modules))
    monkeypatch.setattr(plugins_cmd, '_get_disabled_set', lambda: set())
    monkeypatch.setattr(plugin_isolation, 'import_user_code', lambda path, _name: modules[path.parent.name])
    monkeypatch.setattr(dashboard, '_plugin_api_mount_skip_reason', lambda *args: None)
    monkeypatch.setattr(dashboard, '_plugin_route_secret_scope', lambda: None)

    for name in ('broken', 'bad_state', 'good'):
        folder = tmp_path / name
        folder.mkdir()
        (folder / 'plugin_api.py').touch()
        plugin = {'name': name, 'source': 'bundled', '_dir': str(folder), '_api_file': 'plugin_api.py'}
        assert dashboard._mount_one_plugin_api(app, plugin, set(modules), set())
    dashboard._register_plugin_api_fallback(app)

    with caplog.at_level('WARNING'):
        with TestClient(app) as client:
            assert client.get('/api/health').status_code == 200
            assert client.get('/api/plugins/good/state').json() == {'flag': 42}
            assert client.get('/api/plugins/broken/ping').status_code == 404
            assert client.get('/api/plugins/bad_state/ping').status_code == 404
            assert {'broken', 'bad_state'} <= app.state.plugin_api_refused
            assert not dashboard._plugin_api_mounted(app, 'broken')
            assert not dashboard._plugin_api_mounted(app, 'bad_state')
        # Second app entry must not re-enter refused plugins or restart their legacy handles.
        with TestClient(app) as client:
            assert client.get('/api/health').status_code == 200
            assert client.get('/api/plugins/good/state').json() == {'flag': 42}

    assert loop_thread is not None
    assert events == [
        'broken:start',
        'broken:enter',
        'broken:close-off-loop',
        'bad_state:enter',
        'bad_state:exit',
        'good:enter',
        'good:exit',
        'good:enter',
        'good:exit',
    ]
    assert 'Failed to enter plugin broken router lifespan' in caplog.text
    assert 'Failed to enter plugin bad_state router lifespan' in caplog.text


def test_eager_router_on_startup_failure_and_exit_failure_are_isolated(monkeypatch, tmp_path, caplog):
    from contextlib import asynccontextmanager
    from fastapi import APIRouter
    from fastapi.testclient import TestClient
    from hermes_cli import plugin_isolation

    events = []

    async def bad_startup():
        events.append('bad_startup')
        raise RuntimeError('startup boom')

    @asynccontextmanager
    async def bad_exit_lifespan(target_app):
        events.append('bad_exit:enter')
        yield
        events.append('bad_exit:exit')
        raise RuntimeError('exit boom')

    @asynccontextmanager
    async def sibling_lifespan(target_app):
        events.append('sibling:enter')
        yield
        events.append('sibling:exit')

    bad_start_router = APIRouter(on_startup=[bad_startup])
    bad_start_router.add_api_route('/ping', lambda: {'ok': True})

    bad_exit_router = APIRouter(lifespan=bad_exit_lifespan)
    bad_exit_router.add_api_route('/ping', lambda: {'ok': True})

    sibling_router = APIRouter(lifespan=sibling_lifespan)
    sibling_router.add_api_route('/ping', lambda: {'ok': True})

    modules = {
        'bad_start': SimpleNamespace(router=bad_start_router),
        'bad_exit': SimpleNamespace(router=bad_exit_router),
        'sibling': SimpleNamespace(router=sibling_router),
    }

    app = FastAPI()
    monkeypatch.setattr(plugin_isolation, 'import_user_code', lambda path, _name: modules[path.parent.name])
    monkeypatch.setattr(dashboard, '_plugin_api_mount_skip_reason', lambda *args: None)
    monkeypatch.setattr(dashboard, '_plugin_route_secret_scope', lambda: None)

    for name in ('bad_start', 'bad_exit', 'sibling'):
        folder = tmp_path / name
        folder.mkdir()
        (folder / 'plugin_api.py').touch()
        plugin = {'name': name, 'source': 'bundled', '_dir': str(folder), '_api_file': 'plugin_api.py'}
        assert dashboard._mount_one_plugin_api(app, plugin, set(modules), set())

    with caplog.at_level('WARNING'):
        with TestClient(app) as client:
            assert client.get('/api/plugins/bad_start/ping').status_code == 404
            assert client.get('/api/plugins/bad_exit/ping').status_code == 200
            assert client.get('/api/plugins/sibling/ping').status_code == 200

    assert events == ['bad_startup', 'bad_exit:enter', 'sibling:enter', 'sibling:exit', 'bad_exit:exit']
    assert 'Failed to enter plugin bad_start router lifespan' in caplog.text
    assert 'Failed to exit plugin bad_exit router lifespan' in caplog.text
