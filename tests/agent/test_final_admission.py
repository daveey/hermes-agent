"""Final admission exercised through real plugins, loopback inference and durable history."""
from run_agent import AIAgent

from tests.agent import test_hold_stream_exits as helpers
from tests.fakes.fake_llm_provider import Error, Text, ToolCall

import pytest

held = helpers.held

PLUGIN = '''
def gate(final_response, attempt, hold_budget, **kwargs):
    if 'UNADMITTED' in final_response:
        if attempt < hold_budget:
            return {'hold': True, 'nudge': 'Remove the unadmitted request.'}
        return {'replace': 'Safe replacement.'}
gate.needs_buffer = True
gate.accepts_hold_budget = True
gate.include_background = True
def register(ctx):
    ctx.register_hook('pre_final_gate', gate)
'''


def test_foreground_gate_buffers_without_background_opt_in(held, monkeypatch):
    from agent.delegation_context import KANBAN_ENV_KEYS, owned_kanban_task

    for key in (*KANBAN_ENV_KEYS, 'HERMES_DELEGATED_CHILD_CONTEXT'):
        monkeypatch.delenv(key, raising=False)
    assert owned_kanban_task() == ''
    plugin = PLUGIN.replace('gate.include_background = True\n', '')
    result, shown, displayed, server, _ = held(
        [Text('UNADMITTED request'), Text('Accepted answer.')], plugin_body=plugin)
    assert result['final_response'] == 'Accepted answer.'
    assert shown == []
    assert helpers._assistant_texts(displayed) == ['Accepted answer.']
    assert len(server.main_requests()) == 2
    assert 'UNADMITTED request' in str(server.main_requests()[1]['messages'])
    assert 'UNADMITTED' not in str(result['messages'])


def test_hold_retries_privately_and_cleans_history(held):
    result, shown, displayed, server, _ = held(
        [Text('UNADMITTED request'), Text('Accepted answer.')], plugin_body=PLUGIN)
    assert result['final_response'] == 'Accepted answer.'
    assert shown == []
    assert helpers._assistant_texts(displayed) == ['Accepted answer.']
    assert 'UNADMITTED' not in str(result['messages'])
    replay = server.main_requests()[1]['messages']
    assert any('NOT shown' in str(row.get('content')) for row in replay)
    assert any(row.get('content') == 'UNADMITTED request' for row in replay)


@pytest.mark.parametrize('exit_kind', ['provider-error', 'exception'])
def test_private_retry_does_not_cross_terminal_exit(held, monkeypatch, exit_kind):
    agents = []
    original = helpers._agent
    def capture(*args, **kwargs):
        agent = original(*args, **kwargs)
        agents.append(agent)
        return agent
    monkeypatch.setattr(helpers, '_agent', capture)
    if exit_kind == 'exception':
        class Abort(BaseException):
            pass
        from agent import final_admission
        evaluate = final_admission.evaluate_candidate
        def fail_after_hold(*args, **kwargs):
            answer = evaluate(*args, **kwargs)
            assert answer[1]
            raise Abort('abort after private retry')
        monkeypatch.setattr(final_admission, 'evaluate_candidate', fail_after_hold)
        with pytest.raises(Abort, match='abort after private retry'):
            held([Text('UNADMITTED draft')], plugin_body=PLUGIN)
        assert 'UNADMITTED' not in str(agents[0]._session_messages)
        assert 'Remove the unadmitted request.' not in str(agents[0]._session_messages)
        return
    result, _, _, server, _ = held(
        [Text('UNADMITTED draft'), Error(status=400, message='bad request'), Text('Next answer.')],
        plugin_body=PLUGIN)
    assert result.get('failed')
    assert 'UNADMITTED' not in str(result['messages'])
    assert 'Remove the unadmitted request.' not in str(result['messages'])
    assert 'UNADMITTED' not in str(agents[0]._session_messages)
    agents[0].run_conversation('A different question', conversation_history=result['messages'])
    wire = server.main_requests()[-1]['messages']
    assert 'UNADMITTED' not in str(wire)
    assert 'Remove the unadmitted request.' not in str(wire)
    # Same-turn continuation still had the original pair before terminal cleanup.
    retry = server.main_requests()[1]['messages']
    assert 'UNADMITTED draft' in str(retry)
    assert 'Remove the unadmitted request.' in str(retry)


def test_exhaustion_replaces_instead_of_releasing_rejected_draft(held):
    result, shown, displayed, server, _ = held(
        [Text('UNADMITTED request')] * 3, plugin_body=PLUGIN)
    assert result['final_response'] == 'Safe replacement.'
    assert len(server.main_requests()) == 3
    assert shown == []
    assert helpers._assistant_texts(displayed) == ['Safe replacement.']
    assert 'UNADMITTED' not in str(result['messages'])


def test_budget_exit_rechecks_at_zero_without_extra_inference(held, monkeypatch):
    def no_extra_call(*args, **kwargs):
        raise AssertionError('admission must not request a budget summary')
    monkeypatch.setattr(AIAgent, '_handle_max_iterations', no_extra_call)
    plugin = PLUGIN.replace("return {'replace': 'Safe replacement.'}", "return {'hold': True, 'nudge': 'Still rejected.'}")
    result, shown, displayed, server, _ = held(
        [Text('UNADMITTED request')], plugin_body=plugin, max_iterations=1)
    from agent.final_admission.runtime import WITHHELD
    assert result['final_response'] == WITHHELD
    assert len(server.main_requests()) == 1
    assert shown == []
    assert 'UNADMITTED' not in str(displayed)


def test_transformed_text_is_admitted_after_transform(held):
    plugin = PLUGIN.replace("ctx.register_hook('pre_final_gate', gate)",
        "ctx.register_hook('pre_final_gate', gate)\n    ctx.register_hook('transform_llm_output', lambda **_: 'UNADMITTED transformed')")
    result, shown, displayed, _, _ = held([Text('Allowed draft.')], plugin_body=plugin)
    assert result['final_response'] == 'Safe replacement.'
    assert shown == []
    assert helpers._assistant_texts(displayed) == ['Safe replacement.']
    assert result.get('pre_transform_response') is None


def test_summary_terminal_path_is_guarded(held):
    result, shown, displayed, _, _ = held(
        [ToolCall('todo_list', {}), Text('UNADMITTED summary')], plugin_body=PLUGIN, max_iterations=1)
    assert result['final_response'] == 'Safe replacement.'
    assert shown == []
    assert 'UNADMITTED' not in str(displayed)


def test_gate_failure_is_closed(held):
    plugin = PLUGIN.replace("if 'UNADMITTED' in final_response:", "raise RuntimeError('guard unavailable')\n    if 'UNADMITTED' in final_response:")
    result, shown, displayed, _, _ = held([Text('UNADMITTED request')], plugin_body=plugin)
    from agent.final_admission.runtime import WITHHELD
    assert result['final_response'] == WITHHELD
    assert shown == []
    assert 'UNADMITTED' not in str(displayed)


def test_replacement_clears_native_carriers(held):
    from tests.fakes.providers.openai_responses import FakeResponsesServer, Message, Turn
    plugin = PLUGIN.replace('if attempt < hold_budget:', 'if False:')
    native = Turn([Message('UNADMITTED commentary', phase='commentary'),
                   Message('UNADMITTED final', phase='final_answer')])
    result, shown, displayed, _, _ = held([native], plugin_body=plugin,
        server_cls=FakeResponsesServer, api_mode='codex_responses')
    assert result['final_response'] == 'Safe replacement.'
    assert shown == []
    assert 'UNADMITTED' not in str(result['messages'])
    assert helpers._assistant_texts(displayed) == ['Safe replacement.']
