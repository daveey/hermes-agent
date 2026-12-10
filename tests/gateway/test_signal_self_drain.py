"""SIGUSR1 withdraws producers now but preserves admitted turns through settlement."""
import asyncio
from functools import partial
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.drain_control import gateway_signal_drain, restart_wait_open
from gateway.run_api import GatewayDashboardMount, GatewayRuntimeAPI
from gateway.run_shutdown import GatewayShutdownMixin, _resolve_gateway_exit_verdict


@pytest.fixture
def timers(monkeypatch):
    from hermes_cli import web_server_lifecycle
    factory, exit_process = Mock(return_value=Mock()), Mock()
    monkeypatch.setattr(web_server_lifecycle, "SignalSelfDrain", partial(
        web_server_lifecycle.SignalSelfDrain, timer_factory=factory, exit_process=exit_process))
    return factory, exit_process


@pytest.mark.asyncio
async def test_signal_stops_producers_without_releasing_shutdown_or_interrupting_turn(timers, monkeypatch, tmp_path):
    marker = tmp_path / "signal-retirement"
    monkeypatch.setenv("HERMES_S6_SUPERVISED_CHILD", "1")
    monkeypatch.setenv("HERMES_S6_RETIREMENT_MARKER", str(marker))
    active = [1]
    stopped = asyncio.Event()
    runner = SimpleNamespace(
        _running=True, _draining=False, _shutdown_event=asyncio.Event(),
        _signal_drain_cron_stop=threading.Event(),
        session_runtime_descriptor={"state": "ready", "capabilities": ["turns"]},
        _active_work_count=lambda: active[0], adapters={},
    )
    inbound_stopped = asyncio.Event()
    adapter = SimpleNamespace(stop_inbound=AsyncMock(side_effect=inbound_stopped.set),
                              set_message_handler=Mock())
    runner.adapters["test"] = adapter
    stop_background = Mock()
    mount = GatewayDashboardMount(runner, SimpleNamespace())
    mount.web = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(quiesce_background=stop_background)))
    runner.session_api = SimpleNamespace(app=mount)
    GatewayRuntimeAPI(AsyncMock(), runner, mount)  # observers share the signal event

    async def stop():
        assert active[0] == 0
        stopped.set()
        runner._shutdown_event.set()

    runner.stop = stop
    wait = asyncio.create_task(GatewayShutdownMixin.wait_for_shutdown(runner))
    drain = gateway_signal_drain(runner)
    factory, exit_process = timers
    try:
        drain.request()
        drain.request()
        assert marker.is_file()  # accepted before teardown or the hard exit can run
        assert gateway_signal_drain(runner) is drain
        assert not runner._running and runner._draining
        assert not restart_wait_open(runner)
        assert runner._signal_drain_cron_stop.is_set()
        assert runner._signal_drain_event.is_set()
        stop_background.assert_called_once()
        await asyncio.wait_for(inbound_stopped.wait(), 2)
        await runner._signal_drain_quiesce_task
        assert not stopped.is_set() and not wait.done()
        adapter.set_message_handler.assert_called_once_with(None)
        active[0] = 0
        await asyncio.wait_for(stopped.wait(), 2)
        await asyncio.wait_for(wait, 2)
        await runner._signal_drain_stop_task
        factory.assert_called_once()
        seconds, callback = factory.call_args.args
        assert seconds == 300.0
        assert factory.call_args.kwargs == {"args": (0,)}
        factory.return_value.cancel.assert_not_called()  # covers shutdown tail, too
        callback(0)
        exit_process.assert_called_once_with(0)
        assert marker.is_file()  # finish, not the gateway, consumes the receipt
        assert _resolve_gateway_exit_verdict(runner, False) is True
    finally:
        drain.close()
        wait.cancel()
        await asyncio.gather(wait, return_exceptions=True)


@pytest.mark.asyncio
async def test_signal_wakes_existing_sse_without_cancelling_active_http(timers):
    runner = SimpleNamespace(_running=True, _draining=False, session_runtime_descriptor={"state": "ready"})
    started, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def app(scope, receive, send):
        if scope["method"] == "GET":
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/event-stream")]})
            started.set()
            await asyncio.Event().wait()
        else:
            await release.wait()
            return "finished turn"

    async def send(message):
        sent.append(message)

    api = GatewayRuntimeAPI(app, runner, SimpleNamespace(state=None))
    observer = asyncio.create_task(api({"type": "http", "method": "GET", "path": "/events"}, Mock(), send))
    turn = asyncio.create_task(api({"type": "http", "method": "POST", "path": "/turn"}, Mock(), send))
    try:
        await asyncio.wait_for(started.wait(), 2)
        from gateway.run_api import quiesce_dashboard_background
        runner._signal_self_drain = runner._draining = True
        quiesce_dashboard_background(runner)
        await asyncio.wait_for(observer, 2)
        assert sent[-1]["body"] == b"event: reconnect\ndata: {}\n\n"
        assert not turn.done()
        release.set()
        assert await asyncio.wait_for(turn, 2) == "finished turn"
    finally:
        observer.cancel()
        turn.cancel()
        await asyncio.gather(observer, turn, return_exceptions=True)


def test_close_idle_transports_keeps_busy_session_socket(monkeypatch):
    from gateway.run_api import close_idle_gateway_transports
    from tui_gateway import server
    busy, idle = Mock(spec=["closed", "drain_close"], closed=False), Mock(spec=["closed", "drain_close"], closed=False)
    monkeypatch.setattr(server, "_sessions", {"busy": {"transport": busy}})
    monkeypatch.setattr(server, "_live_transports", {busy, idle})
    monkeypatch.setattr(server, "_session_is_busy", lambda *args: True)
    close_idle_gateway_transports()
    idle.drain_close.assert_called_once()
    busy.drain_close.assert_not_called()


@pytest.mark.asyncio
async def test_cold_dashboard_does_not_start_pollers_after_signal():
    runner = SimpleNamespace(_signal_self_drain=True)
    mount = GatewayDashboardMount(runner, SimpleNamespace())
    with pytest.raises(RuntimeError, match="draining"):
        await mount.ensure()
    assert not mount.loaded
