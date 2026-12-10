"""Browse fanout and network-budget regressions without live Aurora calls."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from hermes_cli.web_routers import sessions
from hermes_cli import web_server_sessions
from persistence.core import read_budget as budget
from persistence.core.errors import StoreUnavailable


def test_budget_shrinks_and_resets(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(budget.time, 'monotonic', lambda: clock[0])
    with budget.read_budget(8):
        assert budget.remaining_timeout(15) == 8
        clock[0] += 6
        assert budget.remaining_timeout(15) == 2
        with budget.read_budget(20):
            assert budget.remaining_timeout(15) == 2
        clock[0] += 2
        with pytest.raises(StoreUnavailable):
            budget.remaining_timeout(15)
    assert budget.remaining_timeout(75) == 75


def test_budget_refuses_retry_sleep(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(budget.time, 'monotonic', lambda: clock[0])
    sleep = Mock()
    monkeypatch.setattr(budget.time, 'sleep', sleep)
    with budget.read_budget(0.1):
        with pytest.raises(StoreUnavailable):
            budget.retry_sleep(0.2)
    sleep.assert_not_called()


@pytest.mark.asyncio
async def test_budget_is_thread_local_and_translates_unavailable():
    def fail():
        assert budget.remaining_timeout(15) <= 8
        raise StoreUnavailable('slow CP')
    with pytest.raises(HTTPException) as exc:
        await asyncio.to_thread(sessions._browse_read, fail)
    assert exc.value.status_code == 503
    assert budget.remaining_timeout(15) == 15


@pytest.mark.asyncio
@pytest.mark.parametrize('prefix', [False, True])
async def test_exact_detail_avoids_catalogue_scan(monkeypatch, prefix):
    row = SimpleNamespace(as_session_row=lambda: {'id': 'exact', 'source': 'cli'})
    repo = SimpleNamespace(get=Mock(side_effect=[None, row] if prefix else [row]),
                           resolve_id=Mock(return_value='exact'))
    store = SimpleNamespace(sessions=repo, close=Mock())
    monkeypatch.setattr(sessions, '_with_db', lambda profile, fn, **kw: fn(store))
    monkeypatch.setattr(sessions, '_serving_profile', lambda profile: 'default')
    result = await sessions.get_session_detail('ex' if prefix else 'exact')
    assert result['id'] == 'exact'
    assert repo.get.call_count == (2 if prefix else 1)
    assert repo.resolve_id.call_count == int(prefix)


@pytest.mark.parametrize('target', ['same', 'next'])
def test_timeline_hydrates_unchanged_owner_once(target):
    repo = SimpleNamespace(get=Mock(return_value=SimpleNamespace(profile_name='default')))
    store = SimpleNamespace(sessions=repo, lineage=SimpleNamespace(resolve_resume_target=lambda sid: target))
    assert sessions._timeline_session_id(store, 'same', 'default') == target
    assert repo.get.call_count == (1 if target == 'same' else 2)


def test_timeline_changed_owner_still_refuses():
    repo = SimpleNamespace(get=Mock(side_effect=[SimpleNamespace(profile_name='default'),
                                               SimpleNamespace(profile_name='other')]))
    store = SimpleNamespace(sessions=repo, lineage=SimpleNamespace(resolve_resume_target=lambda sid: 'other'))
    with pytest.raises(HTTPException) as exc:
        sessions._timeline_session_id(store, 'same', 'default')
    assert exc.value.status_code == 404


def test_page_uses_one_combined_observation():
    repo = SimpleNamespace(list_sessions_with_count=Mock(return_value=([], 12)))
    rows, total = web_server_sessions._session_page(SimpleNamespace(sessions=repo), limit=20, offset=0,
                                                   order_by_last_active=True, compact_rows=True)
    assert rows == [] and total == 12
    repo.list_sessions_with_count.assert_called_once()
    args = repo.list_sessions_with_count.call_args.args
    assert args[0].include_pinned
    assert args[1].exclude_children


@pytest.mark.asyncio
async def test_response_body_timeout_is_retryable(monkeypatch):
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.aurora._transport import AuroraTransport

    client = ControlPlaneClient('http://127.0.0.1:1', timeout=15)
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.side_effect = TimeoutError('slow response body')
    monkeypatch.setattr(client, '_open', Mock(return_value=response))
    transport = AuroraTransport(client)
    with pytest.raises(HTTPException) as exc:
        await asyncio.to_thread(sessions._browse_read, lambda: transport.request('POST', '/api/read'))
    assert exc.value.status_code == 503


def test_client_applies_budget_without_mutating_timeout(monkeypatch):
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.core import deadline_http
    import urllib.request

    client = ControlPlaneClient('http://127.0.0.1:1', timeout=15)
    opened = Mock()
    bounded = Mock()
    monkeypatch.setattr(urllib.request, 'urlopen', opened)
    monkeypatch.setattr(deadline_http, 'open_url', bounded)
    with budget.read_budget(0.1):
        client._open('POST', '/api/readiness', body={})
    assert 0 < bounded.call_args.kwargs['timeout'] <= 0.1
    opened.assert_not_called()
    assert client.timeout == 15
    client._open('POST', '/api/write', body={})
    assert opened.call_args.kwargs['timeout'] == 15
