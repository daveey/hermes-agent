"""Hold real bridge transactions at hot-mount and WebSocket ingress sites."""
from __future__ import annotations

import asyncio
import threading

from agent.secret_scope import current_secret_scope
from hermes_cli import web_server
from hermes_cli.web_server_dashboard import PluginApiWebSocketGate, _plugin_api_hot_mount
from tests.hermes_cli import test_plugin_scope_ingress_off_loop as base

daemon = base.daemon
probe = base.probe
_bundled_root = base._bundled_root
LISTED = base.LISTED


async def _held(make_task, entered):
    """A watchdog makes an on-loop regression fail rather than hang the suite."""
    gaps, stop = [], asyncio.Event()
    ticker = asyncio.create_task(base._ticks(stop, gaps))
    try:
        with base._Bridge() as load:
            watchdog = threading.Timer(3.0, load.release.set)
            watchdog.start()
            try:
                task = asyncio.create_task(make_task())
                await asyncio.sleep(0.4)  # health: allow HX013 -- observe ingress while the bridge is held
                report = {"done_while_held": task.done(), "entered_while_held": bool(entered()),
                          "watchdog": load.release.is_set(), "gap": max(gaps, default=0.0)}
            finally:
                watchdog.cancel()
        report["result"] = await asyncio.wait_for(task, 10)
        return report
    finally:
        stop.set()
        await ticker


def _free(report):
    assert not report["watchdog"], report
    assert report["gap"] < 0.25, report
    assert not report["done_while_held"], report
    assert not report["entered_while_held"], report


def _ws_scope(query=b"", headers=()):
    path = f"/api/plugins/{base.NAME}/events"
    return {"type": "websocket", "path": path, "raw_path": path.encode(), "root_path": "",
            "query_string": query, "app": web_server.app, "headers": list(headers),
            "client": ("127.0.0.1", 50000), "hermes.gateway_socket_peer": ("127.0.0.1", 50000)}


def _drive_gate(scope):
    seen = []

    async def handler(scope, receive, send):
        values = current_secret_scope() or {}
        seen.append({name: values.get(name) for name in base.NAMES})

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        raise AssertionError(f"gate answered: {message}")

    async def run():
        return await _held(lambda: PluginApiWebSocketGate(handler)(scope, receive, send), lambda: seen)

    return asyncio.run(run()), seen


def _warm(probe):
    assert probe.client.get(base.PROBE, headers=probe.owner).json()["values"][LISTED] == "111"


def test_ws_gate_profile_selector_waits_off_loop(probe):
    _warm(probe)
    report, seen = _drive_gate(_ws_scope(query=b"profile=default"))
    _free(report)
    assert len(seen) == 1
    base._complete_publication(seen[0])


def test_ws_native_grant_scope_waits_off_loop(probe):
    _warm(probe)
    store = web_server.app.state.gateway_runner.session_ticket_store
    grant = store.mint(profile_id=str(probe.launch), subject="desktop", purpose="native-http")
    report, seen = _drive_gate(_ws_scope(headers=[(b"x-hermes-gateway-ticket", grant.encode())]))
    _free(report)
    assert len(seen) == 1
    base._complete_publication(seen[0])


def test_hot_mount_fallback_waits_off_loop(probe):
    _warm(probe)
    sent = []
    path = "/api/plugins/not-a-plugin/x"
    scope = {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "root_path": "",
             "query_string": b"profile=default", "headers": [], "app": web_server.app,
             "path_params": {"name": "not-a-plugin", "path": "x"}, "client": ("127.0.0.1", 50000)}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    async def run():
        return await _held(lambda: _plugin_api_hot_mount(scope, receive, send), lambda: sent)

    report = asyncio.run(run())
    _free(report)
    assert sent[0]["status"] == 404
