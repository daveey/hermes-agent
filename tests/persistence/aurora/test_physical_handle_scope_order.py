"""Per-handle labels share one physical owner and its exact-read usage barrier."""
from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError

import pytest

from persistence import ProfileScope
from persistence.aurora import AuroraBackend, _sessions
from persistence.conversation.sessions import NewSession, ReplaceSessionConfig
from persistence.conversation.usage import UsageDelta
from tests.persistence.aurora.test_physical_materialization_usage import Wire


def opened(tmp_path):
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    backend = AuroraBackend(transport=Wire())
    first = backend.open(ProfileScope(tmp_path, 'default'))
    renamed = backend.open(ProfileScope(tmp_path, 'renamed'))
    return backend, first, renamed


def test_alias_handle_retains_scope_but_shares_owner_transactions_and_order(tmp_path):
    backend, first, renamed = opened(tmp_path)
    try:
        for name in ('sessions', 'usage', 'bindings', 'coordination'):
            assert getattr(renamed, name)._ctx.scope.name == 'renamed'
            assert getattr(first, name)._ctx.scope.name == 'default'
        assert first._owner == renamed._owner
        assert first.usage._order is renamed.usage._order
        assert first.sessions._ctx.turn_leases is renamed.sessions._ctx.turn_leases
        assert first.state_meta is renamed.state_meta
        assert renamed.sessions.create(NewSession(session_id='canonical-session', source='cli',
                                                  profile_name='renamed')) == 'canonical-session'
        assert backend.transport.calls[-1][2]['profile_name'] == 'renamed'
        assert backend.transport.calls[-1][2]['physical_owner']['profile_home'] == str(tmp_path)
        assert not any(path.endswith('/epochs') for _, path, _, _ in backend.transport.calls)
    finally:
        backend.close()


@pytest.mark.parametrize('operation', ['get', 'config', 'model', 'replace'])
@pytest.mark.parametrize('on_loop', [False, True])
def test_exact_session_paths_drain_shared_alias_usage(tmp_path, monkeypatch, operation, on_loop):
    backend, first, renamed = opened(tmp_path)
    entered, release, reader_started = threading.Event(), threading.Event(), threading.Event()
    committed = []

    def apply(*args):
        entered.set()
        assert release.wait(5)
        committed.append(7)

    first.usage._apply_delta = apply

    class Records:
        def __init__(self, *args):
            pass

        def get(self, sid):
            return sum(committed)

    monkeypatch.setattr(_sessions, 'HydratedSessionRecords', Records)
    monkeypatch.setattr(_sessions, 'config_value', lambda *args: sum(committed))
    monkeypatch.setattr(_sessions, 'config_state', lambda *args: observed.append(sum(committed)))
    observed = []

    def read():
        reader_started.set()
        if operation == 'get':
            return renamed.sessions.get('canonical-session')
        if operation == 'config':
            return renamed.sessions.get_model_config_value('canonical-session', 'model')
        if operation == 'model':
            renamed.sessions.update_model('canonical-session', 'model')
        else:
            renamed.sessions.replace_session_config('canonical-session', ReplaceSessionConfig(model='model', model_config={}))
        return observed[-1]

    async def loop_read():
        return read()

    writer = threading.Thread(target=first.usage.queue_usage, args=('canonical-session', UsageDelta()))
    try:
        writer.start()
        assert entered.wait(5)
        assert renamed.usage.flush_usage(0) is False
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(asyncio.run, loop_read()) if on_loop else executor.submit(read)
            assert reader_started.wait(5)
            if on_loop and operation == 'get':
                assert future.result(1) == 0  # only get has the loop-thread exception
            else:
                # Bounded wait proves the read cannot pass the accepted write.
                with pytest.raises(TimeoutError):
                    future.result(0.05)
                release.set()
                assert future.result(5) == 7
            release.set()
        writer.join(5)
        assert not writer.is_alive()
        assert renamed.usage.flush_usage(0)
        assert read() == 7
    finally:
        release.set()
        writer.join(5)
        backend.close()


@pytest.mark.parametrize('on_loop', [False, True])
@pytest.mark.parametrize('skip_running_loop', [False, True])
def test_context_barrier_is_finite_and_never_replays_failed_or_pending_writes(tmp_path, on_loop, skip_running_loop):
    from dataclasses import replace

    backend, _first, renamed = opened(tmp_path)
    calls = []

    class PendingOrFailed:
        def flush(self, timeout):
            calls.append(timeout)
            return False

    ctx = replace(renamed.sessions._ctx, usage_order=PendingOrFailed())
    async def run():
        return ctx.flush_usage_for_read(skip_running_loop=skip_running_loop)

    try:
        result = asyncio.run(run()) if on_loop else ctx.flush_usage_for_read(skip_running_loop=skip_running_loop)
        assert result is False
        assert calls == [0. if on_loop and skip_running_loop else 5.]
        assert not backend.transport.calls
        assert replace(ctx, usage_order=None).flush_usage_for_read() is True
    finally:
        backend.close()

pytestmark = pytest.mark.usefixtures("physical_owner_enabled")
