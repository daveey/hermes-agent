"""Bounded MCP resource caching and acknowledged watch-slot retirement (#5478)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp import MCPError, types

from tools.mcp.resource_watch import ResourceWatch, resource_watch


def result(text="value", ttl=1000):
    return types.ReadResourceResult(
        contents=[types.TextResourceContents(uri="file:///resource", text=text)], ttlMs=ttl)


class Session:
    def __init__(self, response=None):
        self.read_resource = AsyncMock(return_value=response or result())
        self.calls = []
        self.remote = set()
        self.unsubscribe_error = None

    async def subscribe_resource(self, uri):
        self.calls.append(("subscribe", uri))
        self.remote.add(uri)
        assert len(self.remote) <= 8

    async def unsubscribe_resource(self, uri):
        self.calls.append(("unsubscribe", uri))
        if self.unsubscribe_error:
            raise self.unsubscribe_error
        self.remote.remove(uri)


class Debounce:
    """Drive only the rotation clock; RPC timeout timers still use the real loop."""
    def __init__(self, monkeypatch):
        self.pending = []
        loop = asyncio.get_running_loop()
        original = loop.call_later

        def later(delay, callback, *args, **kwargs):
            if delay != 0.250:
                return original(delay, callback, *args, **kwargs)
            handle = asyncio.Handle(callback, args, loop)
            self.pending.append(handle)
            return handle

        monkeypatch.setattr(loop, "call_later", later)

    async def fire(self, watch):
        pending, self.pending = self.pending, []
        for handle in pending:
            if not handle.cancelled():
                handle._run()
        task = watch._task
        if task is not None:
            await task


@pytest.mark.asyncio
async def test_ttl_and_zero_bypass():
    now = [0.0]
    session = Session()
    watch = ResourceWatch(session, clock=lambda: now[0])
    first = await watch.read("a")
    assert await watch.read("a") is first
    session.read_resource.assert_awaited_once()
    now[0] = 1.0  # expiry is exclusive, cache hits do not extend it
    await watch.read("a")
    assert session.read_resource.await_count == 2
    session.read_resource.return_value = result(ttl=0)
    await watch.read("zero")
    await watch.read("zero")
    assert session.read_resource.await_count == 4
    await watch.close()


@pytest.mark.asyncio
async def test_oversized_integer_ttl_is_readable_but_not_cached():
    session = Session(result(ttl=10**400))
    watch = ResourceWatch(session)
    assert (await watch.read("a")).contents[0].text == "value"
    await watch.read("a")
    assert session.read_resource.await_count == 2
    await watch.close()


@pytest.mark.asyncio
async def test_cache_lru_entry_bound():
    session = Session(result(ttl=60_000))
    watch = ResourceWatch(session)
    for i in range(256):
        await watch.read(str(i))
    await watch.read("0")  # keep the oldest entry hot
    await watch.read("256")
    await watch.read("0")
    assert session.read_resource.await_count == 257
    await watch.read("1")  # evicted, not the recently read 0
    assert session.read_resource.await_count == 258
    assert len(watch._cache) == 256
    await watch.close()


@pytest.mark.asyncio
async def test_cache_byte_bound_counts_utf8_and_skips_oversized():
    session = Session(result("é" * (3 * 1024 * 1024), ttl=60_000))
    watch = ResourceWatch(session)
    for uri in ("a", "b", "c"):
        await watch.read(uri)
    assert watch._bytes <= 16 * 1024 * 1024
    await watch.read("b")
    assert session.read_resource.await_count == 3
    await watch.read("a")  # six MiB entries cannot all fit
    assert session.read_resource.await_count == 4
    session.read_resource.return_value = result("x" * (16 * 1024 * 1024), ttl=60_000)
    await watch.read("huge")
    await watch.read("huge")
    assert session.read_resource.await_count == 6
    assert watch._bytes <= 16 * 1024 * 1024
    await watch.close()


@pytest.mark.asyncio
async def test_invalidation_fences_inflight_reads():
    session = Session()
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(uri):
        started.set()
        await release.wait()
        return result("stale")

    session.read_resource.side_effect = delayed
    watch = ResourceWatch(session)
    task = asyncio.create_task(watch.read("a"))
    await started.wait()
    watch.invalidate()  # a tools/call completed while resources/read was in flight
    release.set()
    assert (await task).contents[0].text == "stale"  # caller still receives its own RPC
    session.read_resource.side_effect = None
    assert (await watch.read("a")).contents[0].text == "value"
    assert session.read_resource.await_count == 2
    await watch.close()


@pytest.mark.asyncio
async def test_burst_debounce_and_eight_uri_lru_rotation(monkeypatch):
    debounce = Debounce(monkeypatch)
    session = Session(result(ttl=60_000))
    watch = ResourceWatch(session, can_subscribe=True)
    for i in range(20):
        await watch.read(str(i))
    assert session.calls == []
    assert sum(not h.cancelled() for h in debounce.pending) == 1
    await debounce.fire(watch)
    assert session.remote == set(map(str, range(12, 20)))
    await watch.read("12")  # cache hits also count towards watch LRU
    await watch.read("new")
    assert ("unsubscribe", "13") not in session.calls
    await debounce.fire(watch)
    assert session.calls[-2:] == [("unsubscribe", "13"), ("subscribe", "new")]
    assert session.remote == {"12", "14", "15", "16", "17", "18", "19", "new"}
    await watch.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("slots", [0, 8])
async def test_failed_read_preserves_watch_admission(monkeypatch, slots):
    debounce = Debounce(monkeypatch)
    session = Session(result(ttl=60_000))
    watch = ResourceWatch(session, can_subscribe=True)
    error = MCPError(-32002, "Resource not found")
    try:
        for i in range(slots):
            await watch.read(str(i))
        await debounce.fire(watch)
        hot = list(watch._hot)
        active = watch._active.copy()
        remote = session.remote.copy()
        session.calls.clear()
        subscribe = session.subscribe_resource

        async def reject_missing(uri):
            if uri == "missing":
                session.calls.append(("subscribe", uri))
                raise error
            await subscribe(uri)

        session.subscribe_resource = AsyncMock(side_effect=reject_missing)
        session.read_resource.side_effect = error
        with pytest.raises(MCPError, match="Resource not found"):
            await watch.read("missing")
        session.read_resource.assert_awaited_with("missing")
        await debounce.fire(watch)
        assert list(watch._hot) == hot
        assert watch._active == active
        assert session.remote == remote
        assert session.calls == []
        session.subscribe_resource.assert_not_awaited()
        assert not watch._halted
        assert watch._timer is None
        assert watch._task is None

        # A later valid read must still be admitted without reconnecting.
        session.read_resource.side_effect = None
        await watch.read("valid")
        await debounce.fire(watch)
        session.subscribe_resource.assert_awaited_once_with("valid")
        assert "valid" in session.remote
        assert len(session.remote) == min(slots + 1, 8)
        assert not watch._halted
    finally:
        await watch.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_unsubscribe_failure_never_reuses_slot(monkeypatch, failure):
    debounce = Debounce(monkeypatch)
    session = Session()
    watch = ResourceWatch(session, can_subscribe=True, rpc_timeout=0.01)
    for i in range(8):
        await watch.read(str(i))
    await debounce.fire(watch)
    if failure == "error":
        session.unsubscribe_error = RuntimeError("refused")
    else:
        async def hangs(uri):
            session.calls.append(("unsubscribe", uri))
            await asyncio.Event().wait()
        session.unsubscribe_resource = hangs
    await watch.read("ninth")
    await debounce.fire(watch)
    assert len(session.remote) == 8
    assert ("subscribe", "ninth") not in session.calls
    assert watch._halted
    for i in range(100):
        await watch.read(f"later-{i}")
    await debounce.fire(watch)
    assert len([c for c in session.calls if c[0] == "subscribe"]) == 8
    assert len(session.remote) == 8
    assert (await watch.read("still-readable")).contents[0].text == "value"
    await watch.close()


@pytest.mark.asyncio
async def test_subscribe_unknown_outcome_halts_admission(monkeypatch):
    debounce = Debounce(monkeypatch)
    session = Session()

    async def ambiguous(uri):
        session.remote.add(uri)
        raise TimeoutError("server may have subscribed")

    session.subscribe_resource = ambiguous
    watch = ResourceWatch(session, can_subscribe=True)
    await watch.read("one")
    await debounce.fire(watch)
    await watch.read("two")
    await debounce.fire(watch)
    assert session.remote == {"one"}
    assert watch._halted
    await watch.close()


@pytest.mark.asyncio
async def test_notification_routes_through_real_health_handler(monkeypatch):
    from tools.mcp import client
    client._ensure_mcp_sdk()
    server = client.MCPServerTask("resource-test")
    server.session = Session()
    watch = resource_watch(server)
    await watch.read("file:///a")
    await watch.read("file:///b")
    handler = server._make_message_handler()
    notification = types.ResourceUpdatedNotification(
        params=types.ResourceUpdatedNotificationParams(uri="file:///a"))
    # mcp 1.x RootModel vs 2.x union.
    try:
        message = types.ServerNotification(notification)
    except TypeError:
        message = notification
    await handler(message)
    await watch.read("file:///b")
    await watch.read("file:///a")
    assert server.session.read_resource.await_count == 3
    changed = types.ResourceListChangedNotification()
    try:
        message = types.ServerNotification(changed)
    except TypeError:
        message = changed
    await handler(message)
    await watch.read("file:///b")
    assert server.session.read_resource.await_count == 4
    await watch.close()


@pytest.mark.asyncio
async def test_unsupported_server_and_connection_isolation(monkeypatch):
    debounce = Debounce(monkeypatch)
    a, b = Session(result("a")), Session(result("b"))
    server = SimpleNamespace(session=a, _rpc_lock=asyncio.Lock())
    first = resource_watch(server)
    assert (await first.read("same")).contents[0].text == "a"
    await debounce.fire(first)
    assert a.calls == []
    await first.close()
    server.session = b
    second = resource_watch(server)
    assert second is not first
    assert (await second.read("same")).contents[0].text == "b"
    await second.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
async def test_handlers_clear_after_tool_call_and_fence_older_read(monkeypatch, outcome):
    from tools.mcp import client, discovery, handlers

    server = client.MCPServerTask("handler-test")
    server.session = Session()
    server._config = {"url": "http://127.0.0.1/unused"}
    # Transport scheduling is replaced, not the handlers or their RPC/cache paths.
    loop = asyncio.get_running_loop()

    def dispatch(name, srv, op, call, timeout, *args, **kwargs):
        return asyncio.run_coroutine_threadsafe(call(), loop).result(timeout=timeout)

    monkeypatch.setattr(handlers, "_dispatch", dispatch)
    monkeypatch.setattr(handlers, "_trust_gate_check", lambda *a: None)
    monkeypatch.setattr(handlers, "_tool_is_read_only", lambda *a: False)
    monkeypatch.setattr(handlers, "_check_circuit_breaker", lambda *a: None)
    monkeypatch.setattr(handlers, "_acquire_call_server", lambda *a: (server, None))
    monkeypatch.setattr(discovery, "_get_connected_server_for_call", lambda *a: server)
    tool_entered, finish_tool = asyncio.Event(), asyncio.Event()

    async def call_tool(*args, **kwargs):
        tool_entered.set()
        await finish_tool.wait()
        if outcome == "error":
            raise RuntimeError("tool failed after mutating")
        if outcome == "cancel":
            raise asyncio.CancelledError()
        return types.CallToolResult(content=[types.TextContent(type="text", text="ok")])

    server.session.call_tool = call_tool
    read_handler = handlers._make_read_resource_handler("handler-test", 10)
    tool_handler = handlers._make_tool_handler("handler-test", "mutate", 10)
    assert json.loads(await asyncio.to_thread(read_handler, {"uri": "warm"}))["result"] == "value"
    await asyncio.to_thread(read_handler, {"uri": "warm"})
    assert server.session.read_resource.await_count == 1
    call = asyncio.create_task(asyncio.to_thread(tool_handler, {}))
    await tool_entered.wait()
    # Simulate a parallel-safe HTTP read already dispatched while the tool is in flight.
    read_started, finish_read = asyncio.Event(), asyncio.Event()

    async def delayed(uri):
        read_started.set()
        await finish_read.wait()
        return result("stale")

    server.session.read_resource.side_effect = delayed
    old_read = asyncio.create_task(resource_watch(server).read("racing"))
    await read_started.wait()
    finish_tool.set()
    if outcome == "success":
        assert json.loads(await call)["result"] == "ok"
    elif outcome == "error":
        with pytest.raises(RuntimeError, match="tool failed"):
            await call
    else:
        with pytest.raises(asyncio.CancelledError):
            await call
    finish_read.set()
    await old_read
    server.session.read_resource.side_effect = None
    server.session.read_resource.return_value = result("fresh")
    assert json.loads(await asyncio.to_thread(read_handler, {"uri": "warm"}))["result"] == "fresh"
    assert json.loads(await asyncio.to_thread(read_handler, {"uri": "racing"}))["result"] == "fresh"
    assert server.session.read_resource.await_count == 4
    await resource_watch(server).close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", ["missing", None, 60_000])
async def test_default_ttl_is_a_thirty_second_ceiling(ttl):
    now = [0.0]
    # Legacy SDKs have no ttl_ms field; modern SDKs default it to zero.
    response = SimpleNamespace(contents=result().contents, model_dump_json=lambda **kw: '{}')
    if ttl != "missing":
        response.ttlMs = ttl
    session = Session(response)
    watch = ResourceWatch(session, clock=lambda: now[0])
    try:
        first = await watch.read("a")
        now[0] = 29.999
        assert await watch.read("a") is first
        now[0] = 30.0
        await watch.read("a")
        assert session.read_resource.await_count == 2
    finally:
        await watch.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_zero", [False, True])
async def test_wire_ttl_omission_is_not_explicit_zero(monkeypatch, explicit_zero):
    debounce = Debounce(monkeypatch)
    wire = {"contents": [{"uri": "file:///resource", "text": "value"}]}
    response = types.ReadResourceResult.model_validate(
        {**wire, **({"ttlMs": 0} if explicit_zero else {})})
    now = [0.0]
    session = Session(response)
    watch = ResourceWatch(session, can_subscribe=True, clock=lambda: now[0])
    try:
        await watch.read("a")
        await watch.read("a")
        await debounce.fire(watch)
        assert session.read_resource.await_count == (2 if explicit_zero else 1)
        assert session.remote == (set() if explicit_zero else {"a"})
        now[0] = 30.0
        await watch.read("a")
        assert session.read_resource.await_count == (3 if explicit_zero else 2)
    finally:
        await watch.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [result(ttl=0), object(),
                                      result("x" * (16 * 1024 * 1024))])
async def test_uncacheable_reads_do_not_consume_watch_slots(monkeypatch, response):
    debounce = Debounce(monkeypatch)
    session = Session(response)
    watch = ResourceWatch(session, can_subscribe=True)
    try:
        await watch.read("uncacheable")
        await debounce.fire(watch)
        assert session.calls == []
        assert not watch._cache
    finally:
        await watch.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "error", "timeout"])
async def test_retirement_invalidates_cache_even_without_ack(monkeypatch, failure):
    debounce = Debounce(monkeypatch)
    session = Session(result(ttl=30_000))
    watch = ResourceWatch(session, can_subscribe=True, rpc_timeout=0.01)
    try:
        for i in range(8):
            await watch.read(str(i))
        await debounce.fire(watch)
        if failure == "error":
            session.unsubscribe_error = RuntimeError("refused")
        elif failure == "timeout":
            session.unsubscribe_resource = AsyncMock(side_effect=TimeoutError("no acknowledgement"))
        await watch.read("ninth")
        await debounce.fire(watch)
        session.read_resource.return_value = result("fresh")
        assert (await watch.read("0")).contents[0].text == "fresh"
        assert session.read_resource.await_count == 10
    finally:
        await watch.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["subscribe", "unsubscribe"])
async def test_watch_rpc_does_not_block_foreground_handler(monkeypatch, operation):
    from tools.mcp import client, discovery, handlers

    debounce = Debounce(monkeypatch)
    server = client.MCPServerTask("nonblocking-read-test")
    server.session = Session(result(ttl=30_000))
    server.initialize_result = SimpleNamespace(
        capabilities=SimpleNamespace(resources=SimpleNamespace(subscribe=True)))
    watch = resource_watch(server)
    entered, release = asyncio.Event(), asyncio.Event()
    original = getattr(server.session, f"{operation}_resource")

    async def suspended(uri):
        entered.set()
        await release.wait()
        await original(uri)

    loop = asyncio.get_running_loop()

    def dispatch(name, srv, op, call, timeout, *args, **kwargs):
        return asyncio.run_coroutine_threadsafe(call(), loop).result(timeout=timeout)

    monkeypatch.setattr(handlers, "_dispatch", dispatch)
    monkeypatch.setattr(discovery, "_get_connected_server_for_call", lambda *a: server)
    read_handler = handlers._make_read_resource_handler(server.name, 10)
    rotation = None
    try:
        if operation == "unsubscribe":
            for i in range(8):
                await watch.read(str(i))
            await debounce.fire(watch)
        setattr(server.session, f"{operation}_resource", suspended)
        await watch.read("hot")
        rotation = asyncio.create_task(debounce.fire(watch))
        await entered.wait()
        # Both a cache hit and an uncached read must proceed while setup is suspended.
        for uri in ("hot", "fresh"):
            response = await asyncio.wait_for(asyncio.to_thread(read_handler, {"uri": uri}), 2)
            assert json.loads(response)["result"] == "value"
    finally:
        release.set()
        if rotation is not None:
            await rotation
        await watch.close()


@pytest.mark.asyncio
async def test_close_cancels_pending_rotation(monkeypatch):
    debounce = Debounce(monkeypatch)
    session = Session()
    watch = ResourceWatch(session, can_subscribe=True)
    await watch.read("a")
    await watch.close()
    await debounce.fire(watch)
    assert session.calls == []
    assert not watch._cache
