"""CP-backed API admission: off-loop transport and unknown reservation custody."""
from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from gateway.platforms.api_server_run_idempotency import RunIdempotencyStore
from tests.gateway import test_api_aurora_stores as stores
from tests.gateway.test_api_server_runs import _create_runs_app, _make_adapter

# Use the real CPDocument and metadata-CAS protocol rather than the gateway's
# immediate MemoryDocument fixture. The transport is still a controlled double.
documents = stores.documents


@pytest.mark.asyncio
async def test_lost_reservation_reply_never_accepts_or_executes_an_unadmitted_run(documents, monkeypatch):
    wire, create = documents
    adapter = _make_adapter()
    adapter._run_idempotency_store.close()
    adapter._run_idempotency_store = RunIdempotencyStore(document=create('runs', {'rows': []}))
    agent_factory = MagicMock()
    monkeypatch.setattr(adapter, '_create_agent', agent_factory)
    loop_thread = threading.get_ident()
    request = wire.request
    requests = []

    def off_loop(*args, **kwargs):
        assert threading.get_ident() != loop_thread, 'CP transport blocked the HTTP loop'
        requests.append(args)
        return request(*args, **kwargs)

    monkeypatch.setattr(wire, 'request', off_loop)
    wire.lose_ack = True
    async with TestClient(TestServer(_create_runs_app(adapter))) as client:
        first = await client.post('/v1/runs', json={'input': 'hello'}, headers={'Idempotency-Key': 'lost'})
        assert first.status == 503
        assert len(requests) > 0
        writes = wire.writes
        assert writes == 1  # committed reservation, no admission or execution
        wire.lose_ack = False
        for _ in range(2):
            retry = await client.post('/v1/runs', json={'input': 'hello'}, headers={'Idempotency-Key': 'lost'})
            assert retry.status == 503
            assert (await retry.json())['error']['code'] == 'admission_outcome_unknown'
        assert wire.writes == writes  # no forget, second reserve, or hidden replay
        assert not adapter._active_run_tasks
        assert not adapter._run_statuses
        assert not adapter._run_streams
        agent_factory.assert_not_called()
    adapter._run_idempotency_store.close()


@pytest.mark.asyncio
async def test_cold_status_reads_cp_off_loop_and_preserves_scope(documents, monkeypatch):
    wire, create = documents
    adapter = _make_adapter()
    adapter._run_idempotency_store.close()
    store = adapter._run_idempotency_store = RunIdempotencyStore(document=create('runs', {'rows': []}))
    request_context = MagicMock(headers={})
    scope = adapter._run_idempotency_scope(request_context)
    await asyncio.to_thread(store.reserve, scope, 'key', 'fp', 'run_cold', {'status': 'completed'})
    loop_thread = threading.get_ident()
    request = wire.request
    reads = []

    def off_loop(*args, **kwargs):
        assert threading.get_ident() != loop_thread, 'cold CP read blocked the HTTP loop'
        reads.append(args)
        return request(*args, **kwargs)

    monkeypatch.setattr(wire, 'request', off_loop)
    async with TestClient(TestServer(_create_runs_app(adapter))) as client:
        response = await client.get('/v1/runs/run_cold')
        assert response.status == 200
        assert (await response.json())['status'] == 'completed'
        assert len(reads) >= 2  # durable authorization followed by status hydration
        response = await client.get('/v1/runs/run_missing')
        assert response.status == 404
    store.close()

@pytest.mark.asyncio
@pytest.mark.parametrize('door', ['post', 'status', 'events'])
async def test_cp_read_failure_is_retryable_and_never_an_empty_or_accepted_run(door, monkeypatch):
    from persistence.core.errors import StoreUnavailable
    adapter = _make_adapter()
    agent_factory = MagicMock()
    monkeypatch.setattr(adapter, '_create_agent', agent_factory)

    def unavailable(*args, **kwargs):
        raise StoreUnavailable('fixture CP unavailable')

    monkeypatch.setattr(adapter._run_idempotency_store, 'lookup', unavailable)
    monkeypatch.setattr(adapter._run_idempotency_store, 'owns_run', unavailable)
    async with TestClient(TestServer(_create_runs_app(adapter))) as client:
        if door == 'post':
            response = await client.post('/v1/runs', json={'input': 'hello'}, headers={'Idempotency-Key': 'key'})
        else:
            suffix = '/events' if door == 'events' else ''
            response = await client.get('/v1/runs/run_missing' + suffix)
        assert response.status == 503
        assert response.headers['Retry-After'] == '1'
        assert (await response.json())['error']['code'] == 'storage_unavailable'
        agent_factory.assert_not_called()
        assert not adapter._active_run_tasks
    adapter._run_idempotency_store.close()
