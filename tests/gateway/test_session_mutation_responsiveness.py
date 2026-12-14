"""Slow persistence must not starve gateway control socket discovery."""
import asyncio
import json
import threading
from unittest.mock import Mock

import pytest

from gateway.control_socket import GatewayControlServer, resolve_client_socket_path
from gateway.session_contract import SessionRef
from gateway.session_mutations import mutate_session
from tests.gateway.test_aurora_cold_session_mutations import _make_actor, _make_authority, _make_row


@pytest.mark.platforms('posix')
@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['owner', 'receipt', 'authorize_row', 'projection_row'])
async def test_identify_while_remote_mutation_is_blocked(tmp_path, stage):
    sid = 'cold-session'
    authority, store, mutated = _make_authority(tmp_path, _make_row(sid))
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    entered = asyncio.Event()
    release = threading.Event()

    def blocked(value):
        # Fail immediately on the old code rather than deadlocking the test loop.
        assert threading.get_ident() != loop_thread, stage
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), 'test did not release persistence call'
        return value

    store.bindings.relational_local_receipt = Mock()
    store.bindings.handoff_head = Mock(return_value=(None, sid))
    if stage == 'owner':
        store.bindings.handoff_head.side_effect = lambda _: blocked((None, sid))
    elif stage == 'receipt':
        store.runtime.has_mutation_receipt.side_effect = lambda *args: blocked(False)
    else:
        calls = 0

        def get_row(_):
            nonlocal calls
            calls += 1
            if calls == (1 if stage == 'authorize_row' else 2):
                return blocked(_make_row(sid))
            return _make_row(sid)

        store.sessions.get.side_effect = get_row

    server = GatewayControlServer(tmp_path, verb_handlers={'identify': lambda: {'instance': 'test'}})
    assert await server.start()
    task = asyncio.create_task(mutate_session(authority, _make_actor(), SessionRef('default', sid), {
        'session_id': sid, 'request_id': 'archive', 'expected_revision': 1,
        'operation': 'archive', 'payload': {'archived': True},
    }))
    entered_task = asyncio.create_task(entered.wait())
    try:
        done, _ = await asyncio.wait({task, entered_task}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task  # propagate an on-loop assertion, not a misleading timeout
        assert entered_task in done
        assert not task.done()
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(resolve_client_socket_path(tmp_path))), 2)
        try:
            writer.write(b'{"id":1,"verb":"identify"}\n')
            await writer.drain()
            # Event-based overlap is the invariant; the short read deadline also
            # exercises Desktop's discovery budget while the store remains blocked.
            response = json.loads(await asyncio.wait_for(reader.readline(), 0.1))
            assert response['ok'] and response['result']['instance'] == 'test'
            assert not release.is_set() and not task.done()
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        release.set()
        entered_task.cancel()
        await asyncio.gather(entered_task, return_exceptions=True)
        await server.stop()
        result = await task
    assert result['revision'] == 2
    assert len(mutated) == 1


@pytest.mark.asyncio
async def test_live_authorization_stays_on_owner_loop(tmp_path):
    from gateway.session_authority import LiveSession

    authority, _, mutated = _make_authority(tmp_path, _make_row('s'))
    loop_thread = threading.get_ident()
    authority.sessions['s'] = LiveSession(None, 'history:s')

    def authorize(*args):
        assert threading.get_ident() == loop_thread

    authority.authorize.side_effect = authorize
    result = await mutate_session(authority, _make_actor(), SessionRef('default', 's'), {
        'session_id': 's', 'request_id': 'archive', 'expected_revision': 1,
        'operation': 'archive', 'payload': {'archived': True},
    })
    assert result['revision'] == 2 and len(mutated) == 1
    authority.authorize.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['import', 'rewind'])
async def test_preflight_authorization_runs_off_loop(tmp_path, monkeypatch, operation):
    from gateway import session_mutations
    from persistence.core.errors import AuthorityRefusal

    authority, _, mutated = _make_authority(tmp_path, None)
    loop_thread = threading.get_ident()

    def refuse(*args):
        assert threading.get_ident() != loop_thread
        raise AuthorityRefusal('permission_denied')

    monkeypatch.setattr(session_mutations,
                        '_authorize_import' if operation == 'import' else '_control_history', refuse)
    with pytest.raises(AuthorityRefusal, match='permission_denied'):
        await mutate_session(authority, _make_actor(), SessionRef('default', 's'), {
            'session_id': 's', 'request_id': 'refused', 'expected_revision': 0,
            'operation': operation, 'payload': {},
        })
    assert mutated == []
