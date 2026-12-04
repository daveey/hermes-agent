"""Independent review regression: passive history belongs only to real user inputs."""
from unittest.mock import patch
import pytest
from tests.agent.test_gateway_turn_sidecar import _build, _FakeAgent

@pytest.mark.parametrize('mode', ['chat_completions', 'codex_app_server'])
@pytest.mark.parametrize('kind', [None, '', 'internal_notification', 'process_complete', 'async_delegation_complete', 'auto_continue'])
@pytest.mark.parametrize('author', [None, {'id': 'human', 'is_bot': False}, {'id': 'bot:helper', 'is_bot': True}])
def test_owner_notice_context_only_on_real_user_input(mode, kind, author):
    agent = _FakeAgent()
    agent.api_mode = mode
    with patch('agent.auxiliary_client.set_runtime_main', lambda *a, **k: None), patch(
        'agent.card_notices.context.owner_notice_context',
        return_value='card.archived slice-3 by external-session',
    ) as reader:
        result = _build(agent, user_message='Input', persist_user_display_kind=kind, turn_author=author)
    row = result.messages[result.current_turn_user_idx]
    sent = result.user_message if mode == 'codex_app_server' else row.get('api_content', row['content'])
    assert row['content'] == 'Input'
    assert result.active_system_prompt == 'SYSTEM'
    expected = not kind and not (author or {}).get('is_bot')
    assert reader.call_count == int(expected)
    assert ('card.archived' in sent) == expected
