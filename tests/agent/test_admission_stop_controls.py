"""Admission composes with ordinary stop gates and post-transform metadata."""
import pytest

from agent.final_admission import runtime as admission
from agent import turn_finalizer, turn_stop_gates as stops
from tests.agent import test_final_admission_controls as helpers

runtime = helpers.runtime


@pytest.mark.parametrize('cached', [False, True])
def test_stop_refuses_before_judge_even_after_cached_acceptance(runtime, cached):
    agent, manager = runtime
    judged = []
    def judge(final_response, hold_budget, interrupt_requested=False):
        judged.append((final_response, hold_budget, interrupt_requested))
    manager._hooks[admission.HOOK] = [judge]
    admission.begin_turn(agent)
    if cached:
        assert admission.terminal_text(agent, 'private') == 'private'
    before = list(judged)
    agent._interrupt_requested = True
    assert admission.terminal_text(agent, 'private') == admission.WITHHELD
    assert judged == before
    assert agent._final_admission.replaced
    # A new turn has independent custody and is not permanently vetoed.
    agent._interrupt_requested = False
    admission.begin_turn(agent)
    assert admission.terminal_text(agent, 'next') == 'next'
    assert judged[-1] == ('next', 0, False)


@pytest.mark.parametrize('directive', [None, {'hold': True}, {'replace': 'rewritten'}])
def test_stop_during_gate_refuses_without_retry_or_replacement_judge(runtime, directive):
    agent, manager = runtime
    calls = []
    def judge(**kwargs):
        calls.append(kwargs)
        agent._interrupt_requested = True
        return directive
    def later_judge(**kwargs):
        calls.append(kwargs)
    manager._hooks[admission.HOOK] = [judge, later_judge]
    admission.begin_turn(agent)
    rows = [{'role': 'user', 'content': 'question'}]
    assert admission.evaluate_candidate(agent, 'private', rows) == (admission.WITHHELD, False)
    assert len(calls) == 1
    assert rows == [{'role': 'user', 'content': 'question'}]


def test_stop_after_private_hold_never_judges_or_releases_draft(runtime):
    agent, manager = runtime
    judged = []
    def judge(**kwargs):
        judged.append(kwargs)
        return {'hold': True, 'nudge': 'private nudge'}
    manager._hooks[admission.HOOK] = [judge]
    admission.begin_turn(agent)
    rows = [{'role': 'user', 'content': 'question'}]
    assert admission.evaluate_candidate(agent, 'private draft', rows)[1]
    assert rows[-2]['display_kind'] == 'hidden'
    agent._interrupt_requested = True
    assert admission.terminal_text(agent, 'private draft') == admission.WITHHELD
    assert len(judged) == 1
    admission.end_turn(agent, {'messages': rows})
    assert rows == [{'role': 'user', 'content': 'question'}]


@pytest.mark.parametrize('directive,expected', [(None, 'raw'), ({'hold': True}, admission.WITHHELD),
                                               ({'replace': 'safe'}, 'safe')])
def test_non_stop_zero_budget_still_dispatches_judge(runtime, directive, expected):
    agent, manager = runtime
    calls = []
    def judge(hold_budget, interrupt_requested, **kwargs):
        calls.append((hold_budget, interrupt_requested))
        return directive
    manager._hooks[admission.HOOK] = [judge]
    admission.begin_turn(agent)
    assert admission.terminal_text(agent, 'raw') == expected
    assert calls and all(call == (0, False) for call in calls)


@pytest.mark.parametrize('directive,expected,retry', [
    (None, 'raw', False), ({'replace': 'safe'}, 'safe', False),
    ({'hold': True}, None, True),
])
def test_admission_precedes_stop_gates_without_skipping_them(runtime, monkeypatch, directive, expected, retry):
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: directive]
    admission.begin_turn(agent)
    observed = []
    monkeypatch.setattr(stops, '_late_lsp_verdicts', lambda a: None)
    monkeypatch.setattr(stops, '_verify_on_stop_nudge', lambda a: None)
    def verify(a, candidate, attempt):
        observed.append(('verification', candidate))
    monkeypatch.setattr(stops, '_pre_verify_nudge', verify)
    monkeypatch.setattr(stops, '_kanban_stop_nudge', lambda a, rows: observed.append(('worker', rows)))
    rows = [{'role': 'user', 'content': 'question'}]
    final = {'role': 'assistant', 'content': 'raw', 'reasoning': 'native'}
    verdict = stops.apply_stop_gates(agent, final, final_response='raw', messages=rows,
        conversation_history=None, pending_verification_response=None,
        pending_verification_response_previewed=False)
    assert verdict.continue_turn is retry
    assert verdict.final_response == expected
    if retry:
        assert observed == [] and rows[-1][admission.FLAG] is True
        assert verdict.pending_verification_response == admission.WITHHELD
    else:
        assert observed == [('verification', expected), ('worker', rows)]
        assert final == ({'role': 'assistant', 'content': 'safe', 'display_kind': 'hidden'}
                         if directive else {'role': 'assistant', 'content': 'raw', 'reasoning': 'native'})


@pytest.mark.parametrize('replace', [False, True])
def test_first_transform_metadata_records_only_actual_admission_rewrite(runtime, monkeypatch, replace):
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: {'replace': 'safe'} if replace else None]
    admission.begin_turn(agent)
    monkeypatch.setattr(turn_finalizer, '_invoke_hook_safely', lambda *a, **k: [])
    expected = ('safe', True, 'raw') if replace else ('raw', False, None)
    assert turn_finalizer.apply_llm_output_transform(agent, 'raw', turn_id='turn') == expected
    assert agent._llm_output_transform == ('turn', expected[1], expected[2])
