"""Admission composes with ordinary stop gates and post-transform metadata."""
import pytest

from agent.final_admission import runtime as admission
from agent import turn_finalizer, turn_stop_gates as stops
from tests.agent import test_final_admission_controls as helpers

runtime = helpers.runtime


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
