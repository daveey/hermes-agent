"""Bounded process-local retirement keeps admitted work, not observers, alive."""
import asyncio
import os
import signal
from unittest.mock import Mock

import pytest

from hermes_cli.backend_retirement import RetirementFence
from hermes_cli.web_server_lifecycle import SignalSelfDrain, observer_drain_app
from types import SimpleNamespace


def test_drain_closes_admission_without_dropping_existing_reservations():
    fence = RetirementFence()
    assert fence.acquire()
    fence.begin_drain()
    assert not fence.acquire()
    assert fence.active_count() == 1
    fence.release()
    assert fence.active_count() == 0
    assert not fence.acquire()


@pytest.mark.asyncio
async def test_signal_quiesces_then_closes_observers_and_waits_for_turn():
    calls = []
    done = asyncio.Event()
    idle = [False]
    timer = Mock()
    factory = Mock(return_value=timer)
    drain = SignalSelfDrain(
        quiesce=lambda: calls.append('stop'), idle=lambda: idle[0],
        close_idle=lambda: calls.append('close'),
        finish=lambda: done.set(), timer_factory=factory)
    try:
        drain.request()
        drain.request()
        assert calls == ['stop']
        await asyncio.sleep(0)
        assert calls == ['stop', 'close']
        assert not done.is_set()
        idle[0] = True
        await asyncio.wait_for(done.wait(), 2)
        factory.assert_called_once()
        assert factory.call_args.args[0] == 300.0
        timer.start.assert_called_once()
        # Backstop remains armed through final persistence and thread teardown.
        timer.cancel.assert_not_called()
    finally:
        drain.close()
    timer.cancel.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('already_draining', [False, True])
async def test_idle_sse_reconnects_without_waiting_for_another_event(already_draining):
    state = SimpleNamespace(signal_drain_event=asyncio.Event())
    started = asyncio.Event()
    stopped = asyncio.Event()
    messages = []

    async def app(scope, receive, send):
        try:
            await send({'type': 'http.response.start', 'status': 200,
                        'headers': [(b'content-type', b'text/event-stream')]})
            started.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def send(message):
        messages.append(message)

    if already_draining:
        state.signal_drain_event.set()
    task = asyncio.create_task(observer_drain_app(app, state)(
        {'type': 'http', 'method': 'GET'}, Mock(), send))
    await asyncio.wait_for(started.wait(), 2)
    state.signal_drain_event.set()
    await asyncio.wait_for(task, 2)
    assert stopped.is_set()
    assert messages[-1] == {'type': 'http.response.body',
                            'body': b'event: reconnect\ndata: {}\n\n', 'more_body': False}


@pytest.mark.asyncio
async def test_drain_does_not_cancel_non_observer_http_request():
    state = SimpleNamespace(signal_drain_event=asyncio.Event())
    state.signal_drain_event.set()
    finish = asyncio.Event()
    started = asyncio.Event()

    async def app(scope, receive, send):
        started.set()
        await finish.wait()
        return 'completed'

    task = asyncio.create_task(observer_drain_app(app, state)(
        {'type': 'http', 'method': 'POST'}, Mock(), Mock()))
    await asyncio.wait_for(started.wait(), 2)
    assert not task.done()
    finish.set()
    assert await asyncio.wait_for(task, 2) == 'completed'


@pytest.mark.asyncio
@pytest.mark.parametrize('previous', [None, signal.SIG_DFL])
async def test_desktop_handler_restores_foreign_or_default_handler(monkeypatch, previous):
    if not hasattr(signal, 'SIGUSR1'):
        pytest.skip('SIGUSR1 is unavailable')
    from hermes_cli.web_server_lifecycle import desktop_signal_drain
    loop = asyncio.get_running_loop()
    install, remove, restore = Mock(), Mock(), Mock()
    monkeypatch.setattr(loop, 'add_signal_handler', install)
    monkeypatch.setattr(loop, 'remove_signal_handler', remove)
    monkeypatch.setattr(signal, 'getsignal', lambda sig: previous)
    monkeypatch.setattr(signal, 'signal', restore)
    app = SimpleNamespace(state=SimpleNamespace())
    with desktop_signal_drain(SimpleNamespace(should_exit=False), app):
        install.assert_called_once()
        assert isinstance(app.state.signal_drain_event, asyncio.Event)
    remove.assert_called_once_with(signal.SIGUSR1)
    restore.assert_called_once_with(signal.SIGUSR1, signal.SIG_DFL)


@pytest.mark.asyncio
async def test_hard_cap_exits_zero_even_if_loop_or_probe_cannot_finish():
    timers = []
    exit_process = Mock()

    def timer_factory(seconds, callback, args):
        timers.append((seconds, callback, args))
        return Mock()

    drain = SignalSelfDrain(quiesce=Mock(), idle=lambda: None,
                            close_idle=Mock(), finish=Mock(),
                            timer_factory=timer_factory, exit_process=exit_process)
    try:
        drain.request()
        seconds, callback, args = timers[0]
        assert seconds == 300.0
        callback(*args)
        exit_process.assert_called_once_with(0)
        drain._finish.assert_not_called()
    finally:
        drain.close()
