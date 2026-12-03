"""Admission selection and failure controls through the real PluginManager dispatch."""
import os
import threading
from contextlib import nullcontext
from types import SimpleNamespace

from agent.delegation_context import delegated_child_context, owned_kanban_task

import pytest

from agent.final_admission import PRE_FINAL_GATE_CAPABILITIES
from agent.final_admission import runtime as admission
from hermes_cli import plugins
from agent.conversation_compression import _is_real_user_message


@pytest.fixture
def runtime(monkeypatch):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, 'get_plugin_manager', lambda: manager)
    for key in tuple(os.environ):
        if key.startswith(('HERMES_KANBAN', 'HERMES_CONTROL_PLANE')) or key == 'HERMES_DELEGATED_CHILD_CONTEXT':
            monkeypatch.delenv(key)
    assert owned_kanban_task() == ''
    monkeypatch.setattr(plugins, '_resolve_hook_callback_timeout', lambda: 0.1)
    agent = SimpleNamespace(platform='cli', session_id='test', model='fake', _hold_stream=False)
    return agent, manager


def test_capabilities_are_readonly_and_versioned():
    assert dict(PRE_FINAL_GATE_CAPABILITIES) == dict(version=1, replace=True, accepts_hold_budget=True,
                                                   needs_buffer=True, post_transform_release=True,
                                                   interrupt_precedence=True)
    with pytest.raises(TypeError):
        PRE_FINAL_GATE_CAPABILITIES['replace'] = False


@pytest.mark.parametrize('context', ['foreground', 'desktop', 'empty-worker', 'cron', 'child', 'worker',
                                     'aurora-worker', 'fork', 'disabled-persistence'])
@pytest.mark.parametrize('opt_in', [False, True])
def test_background_and_fork_opt_ins(runtime, monkeypatch, context, opt_in):
    agent, manager = runtime
    def guard(**kwargs):
        return {'replace': 'safe'}
    guard.include_background = opt_in
    guard.include_forks = opt_in
    attributes = {'cron': ('platform', 'cron'), 'desktop': ('platform', 'desktop'),
                  'child': ('_delegate_depth', 1), 'fork': ('_turn_origin', 'review'),
                  'disabled-persistence': ('_persist_disabled', True)}
    if context in attributes:
        setattr(agent, *attributes[context])
    if context in {'worker', 'child', 'empty-worker'}:
        monkeypatch.setenv('HERMES_KANBAN_TASK', '   ' if context == 'empty-worker' else 'test-worker')
    if context == 'aurora-worker':
        monkeypatch.setenv('HERMES_CONTROL_PLANE_CARD_ID', 'test-worker')
    manager._hooks[admission.HOOK] = [guard]
    with delegated_child_context() if context == 'child' else nullcontext():
        assert owned_kanban_task() == ('test-worker' if context in {'worker', 'aurora-worker'} else '')
        admission.begin_turn(agent)
        eligible = opt_in or context in {'foreground', 'desktop', 'empty-worker'}
        assert agent._final_admission.callbacks == ((guard,) if eligible else ())
        assert agent._hold_stream is eligible
        assert admission.terminal_text(agent, 'raw') == ('safe' if eligible else 'raw')


def test_snapshot_survives_reload_and_resets_next_turn(runtime):
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: {'replace': 'safe'}]
    admission.begin_turn(agent)
    manager._hooks.clear()
    assert admission.terminal_text(agent, 'raw') == 'safe'
    agent._hold_stream = False
    admission.begin_turn(agent)
    assert admission.terminal_text(agent, 'raw') == 'raw'
    assert not agent._hold_stream


@pytest.mark.parametrize('directive', [False, 'wrong', {}, {'replace': ''}, {'replace': 42}, {'append': 'unsafe'},
                                       {'action': 'block'}])
def test_malformed_or_block_directive_cannot_admit(runtime, directive):
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: directive]
    admission.begin_turn(agent)
    assert admission.evaluate_candidate(agent, 'raw', []) == (admission.WITHHELD, False)


@pytest.mark.parametrize('second', ['safe', 'different'])
def test_replacement_consensus(runtime, second):
    agent, manager = runtime
    inspected = []
    def first(final_response, **kwargs):
        inspected.append(final_response)
        return {'replace': 'safe'}
    def other(final_response, **kwargs):
        inspected.append(final_response)
        return {'replace': second}
    manager._hooks[admission.HOOK] = [first, other]
    admission.begin_turn(agent)
    assert admission.terminal_text(agent, 'raw') == ('safe' if second == 'safe' else admission.WITHHELD)
    assert inspected == ['raw', 'raw', ('safe' if second == 'safe' else admission.WITHHELD),
                         ('safe' if second == 'safe' else admission.WITHHELD)]


@pytest.mark.parametrize('retry', [True, False])
def test_mixed_hold_and_replace_withholds(runtime, retry):
    agent, manager = runtime
    seen = []
    def mixed(hold_budget, **kwargs):
        seen.append(hold_budget)
        return {'replace': 'safe', 'hold': True, 'nudge': 'revise'}
    manager._hooks[admission.HOOK] = [mixed]
    admission.begin_turn(agent)
    rows = [{'role': 'user', 'content': 'question'}]
    if retry:
        assert admission.evaluate_candidate(agent, 'raw', rows) == (admission.WITHHELD, True)
        assert rows[-1]['content'].endswith('revise')
        assert seen == [2]
    else:
        assert admission.terminal_text(agent, 'raw') == admission.WITHHELD
        assert rows == [{'role': 'user', 'content': 'question'}]
        assert seen == [0]


@pytest.mark.parametrize('result_kind', ['dict', 'none', 'non-dict'])
@pytest.mark.parametrize('has_state', [True, False])
def test_end_turn_cleans_independent_histories_and_preserves_aliases(result_kind, has_state):
    keep = {'role': 'user', 'content': 'real'}
    private = {'role': 'user', 'content': 'private', admission.FLAG: True}
    # Preserve unflagged and false-flagged rows, including non-dict extension data.
    ordinary = [keep, {'role': 'assistant', admission.FLAG: False}, 'extension']
    live, returned, snapshot = (ordinary + [private] for _ in range(3))
    agent = SimpleNamespace(_session_messages=live)
    if has_state:
        agent._final_admission = admission.Admission(None, (), turn_rows=snapshot)
    result = {'messages': returned} if result_kind == 'dict' else (None if result_kind == 'none' else [])
    admission.end_turn(agent, result)
    assert agent._session_messages is live and live == ordinary
    assert returned == (ordinary if result_kind == 'dict' else ordinary + [private])
    assert snapshot == (ordinary if has_state else ordinary + [private])
    # Missing, malformed, and already-clean histories are harmless and idempotent.
    admission.end_turn(agent, result)
    admission.end_turn(SimpleNamespace(_session_messages='not a history', _final_admission=False), {'messages': None})
    admission.end_turn(SimpleNamespace(), None)


def test_hold_at_zero_and_interrupt_cannot_release(runtime):
    agent, manager = runtime
    observed = []
    def guard(hold_budget, **kwargs):
        observed.append(hold_budget)
        return {'hold': True}
    manager._hooks[admission.HOOK] = [guard]
    admission.begin_turn(agent)
    agent._interrupt_requested = True
    rows = [{'role': 'user', 'content': 'question'}]
    assert admission.evaluate_candidate(agent, 'raw', rows) == (admission.WITHHELD, False)
    assert rows == [{'role': 'user', 'content': 'question'}]
    assert observed == []


def test_raising_dispatch_and_callback_fail_closed(runtime, monkeypatch):
    agent, manager = runtime
    def bad(**kwargs):
        raise ValueError('unavailable')
    manager._hooks[admission.HOOK] = [bad]
    admission.begin_turn(agent)
    assert admission.terminal_text(agent, 'raw') == admission.WITHHELD
    monkeypatch.setattr(manager, '_run_hook_callbacks', bad)
    assert admission.terminal_text(agent, 'other raw') == admission.WITHHELD


def test_timeout_and_suppression_stay_closed(runtime):
    agent, manager = runtime
    release, done = threading.Event(), threading.Event()
    def hung(**kwargs):
        try:
            release.wait(2)
        finally:
            done.set()
    hung.hermes_hook_timeout = 0.01
    manager._hooks[admission.HOOK] = [hung]
    admission.begin_turn(agent)
    try:
        assert admission.terminal_text(agent, 'raw') == admission.WITHHELD
        assert admission.terminal_text(agent, 'other') == admission.WITHHELD
    finally:
        release.set()
        assert done.wait(2)


def test_safe_worker_policy_has_no_plugin_execution(runtime, monkeypatch):
    agent, manager = runtime
    def forbidden(**kwargs):
        pytest.fail('safe worker must not run a plugin')
    manager._hooks[admission.HOOK] = [forbidden]
    monkeypatch.setattr('agent.safe_worker_policy.safe_worker_enabled', lambda: True)
    admission.begin_turn(agent)
    assert admission.terminal_text(agent, 'raw') == 'raw'
    assert not manager.invoke_hook(admission.HOOK)


def test_turn_evidence_keeps_tools_but_not_prior_turns_or_retry_boundary(runtime):
    agent, manager = runtime
    seen = []
    def guard(turn_messages, **kwargs):
        seen.append(turn_messages)
        return {'hold': True, 'nudge': 'redo'}
    manager._hooks[admission.HOOK] = [guard]
    admission.begin_turn(agent)
    rows = [{'role': 'user', 'content': 'old'}, {'role': 'assistant', 'content': 'old answer'},
            {'role': 'user', 'content': 'new'}, {'role': 'assistant', 'tool_calls': []},
            {'role': 'tool', 'content': 'new tool'}]
    assert _is_real_user_message(rows[2])
    assert admission.evaluate_candidate(agent, 'raw', rows)[1]
    admission.terminal_text(agent, 'still raw')
    assert seen[0] == rows[2:5]
    assert seen[1] == rows[2:]
    assert rows[-1]['content'].endswith('redo')


def test_acceptance_cache_and_absent_state_are_not_retries(runtime):
    agent, manager = runtime
    calls = []
    manager._hooks[admission.HOOK] = [lambda **kwargs: calls.append(kwargs['final_response'])]
    admission.begin_turn(agent)
    rows = [{'role': 'user', 'content': 'current'}]
    assert admission.evaluate_candidate(agent, 'accepted', rows) == ('accepted', False)
    assert admission.evaluate_candidate(agent, 'accepted', rows) == ('accepted', False)
    assert calls == ['accepted']
    assert admission.terminal_text(agent, None) is None
    assert admission.terminal_text(agent, 42) == 42
    assert calls == ['accepted']
    agent._final_admission = None
    assert admission.evaluate_candidate(agent, 'plain', rows) == ('plain', False)
    assert admission.terminal_text(agent, 'plain') == 'plain'
    assert admission.terminal_text(agent, None) is None


def test_admission_replacement_clears_carriers_but_acceptance_preserves_them(runtime):
    from agent.stream_delivery import publish_held_final_row
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: {'replace': 'safe'}]
    admission.begin_turn(agent)
    assert admission.terminal_text(agent, 'raw') == 'safe'
    row = {'role': 'assistant', 'content': 'raw', 'api_content': 'raw', 'reasoning': 'private',
           'codex_message_items': [{'type': 'message', 'content': 'raw'}], 'display_kind': 'hidden'}
    publish_held_final_row(agent, row, 'safe', False)
    assert row == {'role': 'assistant', 'content': 'safe'}
    agent._final_admission.replaced = False
    row = {'role': 'assistant', 'content': 'accepted', 'api_content': 'accepted', 'display_kind': 'hidden'}
    publish_held_final_row(agent, row, 'accepted', False)
    assert row == {'role': 'assistant', 'content': 'accepted', 'api_content': 'accepted'}
