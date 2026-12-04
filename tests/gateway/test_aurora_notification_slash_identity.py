"""Real messaging slash entry must sign only the trusted event's durable SID."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.platforms.base import MessageEvent
from gateway.run import GatewayRunner
from gateway.session_context import clear_session_vars
from hermes_cli import aurora_kanban, control_plane
from hermes_cli.aurora_notifications import client as producer
from tests.hermes_cli.test_aurora_notification_bindings import KEY


@pytest.mark.asyncio
@pytest.mark.parametrize('board', ['', '--board default ', '--board=default ',
                                  '--b default ', '--b=default ', '--bo default ', '--bo=default ',
                                  '--boa default ', '--boa=default ',
                                  '--boar default ', '--boar=default '])
@pytest.mark.parametrize('action', ['notify-subscribe', 'notify-unsubscribe'])
@pytest.mark.parametrize('wrapped', [False, True])
@pytest.mark.parametrize('wrapped_board', [False, True])
@pytest.mark.parametrize('extra', ['', '--session-id current-sid --platform telegram --chat-id current-chat',
                                   '--session-id foreign-sid', '--chat-id foreign-chat',
                                   '--platform discord', '--thread-id foreign-thread'])
async def test_messaging_notification_identity(monkeypatch, action, extra, board, wrapped, wrapped_board):
    clear_session_vars([])
    monkeypatch.setattr(aurora_kanban, 'is_enabled', lambda: True)
    monkeypatch.setattr(control_plane, 'configured_url', lambda *a: 'https://cp.example')
    monkeypatch.setattr(producer, 'get_secret_str', lambda name: json.dumps(KEY))
    calls = []

    def request(self, method, path, *, body, notification_credential):
        calls.append(body)
        return {'ok': True, 'binding': {**body, 'released': path.endswith('/release'),
                                      'evidence_source': 'authenticated_gateway_v1'}}

    monkeypatch.setattr(aurora_kanban.AuroraKanbanClient, '_request', request)
    source = SimpleNamespace(platform=Platform.TELEGRAM, chat_id='current-chat', thread_id=None,
                             profile='default')
    runner = SimpleNamespace(async_session_store=SimpleNamespace(
        get_or_create_session=AsyncMock(return_value=SimpleNamespace(session_id='current-sid'))))
    # POSIX shlex preserves the inner pair; run_slash removes it again.
    if wrapped:
        action = f"'\"{action}\"'"
    if wrapped_board:
        board = ' '.join(f"'\"{token}\"'" for token in board.split()) + ' '
    event = MessageEvent(text=f'/kanban {board}{action} card-a {extra}', source=source)
    output = await GatewayRunner._handle_kanban_command(runner, event)
    if 'foreign' in extra or 'discord' in extra:
        assert calls == [], output
        assert 'differs from current session' in output
    else:
        assert len(calls) == 1, output
        assert calls[0]['session_id'] == 'current-sid'
    # Worker thread binding must not leak back into the caller's context.
    from gateway.session_context import get_session_env
    assert get_session_env('HERMES_SESSION_ID') == ''
