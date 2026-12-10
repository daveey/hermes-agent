"""Canonical Desktop dispatch bounds reads before adoption and preserves outage metadata."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from gateway.session_controls import AuthorityConnection
from gateway.session_contract import SessionActor
from persistence.core.errors import StoreUnavailable
from persistence.core.read_budget import remaining_timeout


@pytest.mark.parametrize('phase', ['adoption', 'handler', 'resume'])
def test_resume_budget_and_structured_outage(monkeypatch, phase):
    import gateway.session_authorities as owners
    import gateway.session_local_adoption as adoption
    import gateway.session_presence as presence
    import gateway.session_controls as controls
    import gateway.session_policy_refresh as refresh

    connection = object.__new__(AuthorityConnection)
    connection.actor = SessionActor('reader', 'profile', frozenset({'session:read'}), 'transport')
    connection.authority = SimpleNamespace(profile_id='profile', sessions={})
    connection._operator = False
    connection.replay_cursors = {}
    connection.reconnects = set()
    observations = []

    def fail():
        observations.append(remaining_timeout(60))
        raise StoreUnavailable('temporarily offline', retry_after_ms=1250)

    async def adopt(*_):
        if phase == 'adoption':
            await asyncio.to_thread(fail)

    async def resume(*_):
        await asyncio.to_thread(fail)

    async def settled(*_):
        return None

    @asynccontextmanager
    async def scope(*_):
        yield

    monkeypatch.setattr(adoption, 'adopt_before_restore', adopt)
    monkeypatch.setattr(owners, 'async_owner_scope', scope)
    monkeypatch.setattr(presence, 'touch', lambda *_: None)
    monkeypatch.setattr(refresh, 'refresh_settled', settled)
    monkeypatch.setattr(controls, 'authority_persistence', lambda *_: SimpleNamespace(
        sessions=SimpleNamespace(get=lambda *_: fail())))
    handler = connection.resume if phase == 'resume' else resume
    monkeypatch.setattr(connection, 'handlers', lambda: {'session.resume': handler})
    result = asyncio.run(connection.dispatch({'jsonrpc': '2.0', 'id': 1,
                                             'method': 'session.resume', 'params': {'session_id': 'stored'}}))
    assert 0 < observations[0] <= 8
    assert remaining_timeout(60) == 60
    data = result['error']['data']
    assert result['id'] == 1
    assert data == {'reason': 'storage_unavailable', 'code': 'storage_unavailable',
                    'cause': 'store_unavailable', 'transient': True, 'retry_after_ms': 1250}
