"""The event-loop diagnostic follows the production Aurora transport."""
import asyncio
from types import SimpleNamespace

import pytest

import hermes_state_loop_guard as guard
from persistence.aurora._transport import AuroraTransport


@pytest.fixture(autouse=True)
def clean_guard():
    guard.uninstall()
    yield
    guard.uninstall()


def test_raise_prevents_sync_request_on_event_loop_but_allows_worker_thread():
    calls = []
    client = SimpleNamespace(request=lambda *a, **kw: calls.append(a) or {"ok": True})
    transport = AuroraTransport(client=client)
    guard.install("raise")

    async def exercise():
        with pytest.raises(guard.LoopSessionDBCall):
            transport.request("GET", "/fixture")
        assert calls == []
        assert await asyncio.to_thread(transport.request, "GET", "/fixture") == {"ok": True}

    asyncio.run(exercise())
    assert len(calls) == 1


def test_record_is_idempotent_and_uninstall_restores_real_method():
    original = AuroraTransport._request
    client = SimpleNamespace(request=lambda *a, **kw: {"ok": True})
    transport = AuroraTransport(client=client)
    guard.install("record")
    wrapped = AuroraTransport._request
    guard.install("record")
    assert AuroraTransport._request is wrapped

    async def exercise():
        assert transport.request("POST", "/fixture", body={}) == {"ok": True}

    asyncio.run(exercise())
    assert [row["kind"] for row in guard.recorded()] == ["request"]
    guard.uninstall()
    assert AuroraTransport._request is original
    assert guard.recorded() == []
