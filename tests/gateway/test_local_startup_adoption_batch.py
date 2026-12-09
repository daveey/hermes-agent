"""Startup batches read-only catch-up checks, never the fenced adoption writes."""
import asyncio
from contextvars import ContextVar
import threading
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_startup_due_reads_overlap_but_adoption_stays_ordered(monkeypatch):
    from gateway import session_local_adoption as adoption

    authority = SimpleNamespace()
    marker = ContextVar('local_adoption_fixture', default='missing')
    token = marker.set('owner')
    barrier = threading.Barrier(2)
    loop_thread = threading.get_ident()
    writes = []
    monkeypatch.setattr('gateway.session_local_recovery.local_receipt_ids', lambda authority: ['a', 'b'])

    def due(owner, sid):
        assert owner is authority
        assert marker.get() == 'owner'
        assert threading.get_ident() != loop_thread
        barrier.wait(timeout=5)
        return {'session_id': sid}

    def adopt(owner, sid, receipt):
        assert owner is authority and receipt == {'session_id': sid}
        assert threading.get_ident() != loop_thread
        writes.append(sid)

    monkeypatch.setattr(adoption, '_due', due)
    monkeypatch.setattr(adoption, '_adopt', adopt)
    try:
        await asyncio.wait_for(adoption.adopt_local_compressions(authority), 10)
    finally:
        marker.reset(token)
    assert writes == ['a', 'b']
