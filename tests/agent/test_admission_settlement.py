"""Terminal metadata, snapshot and publication controls for final admission."""
import pytest

from tests.agent import test_final_admission_controls as helpers
from agent.final_admission import runtime as admission
from agent.turn_finalizer import _store_rewrite_on_tail, apply_llm_output_transform, settle_held_final

runtime = helpers.runtime


@pytest.mark.parametrize('empty', [False, True])
def test_hook_payload_identity_and_optional_values(runtime, empty):
    agent, manager = runtime
    expected = {'session_id': '', 'model': '', 'platform': '', 'turn_id': ''} if empty else {
        'session_id': 'test', 'model': 'fake', 'platform': 'cli', 'turn_id': 'turn'}
    agent._current_turn_id = None if empty else 'turn'
    if empty:
        agent.session_id = agent.platform = agent.model = None
        agent._delegate_depth = None
    def guard(**kwargs):
        assert {key: kwargs[key] for key in expected} == expected
    manager._hooks[admission.HOOK] = [guard]
    admission.begin_turn(agent)
    assert admission.terminal_text(agent, 'accepted') == 'accepted'


def test_empty_gate_preserves_transform_hold_and_skips_dispatch(runtime, monkeypatch):
    agent, manager = runtime
    agent._hold_stream = True
    admission.begin_turn(agent)
    assert agent._hold_stream
    def forbidden(*args, **kwargs):
        pytest.fail('empty admission must not dispatch')
    monkeypatch.setattr(manager, '_run_hook_callbacks', forbidden)
    assert admission.evaluate_candidate(agent, 'raw', []) == ('raw', False)
    assert admission.terminal_text(agent, 'raw') == 'raw'


@pytest.mark.parametrize('nudge,expected', [('redo', 'redo'), (' ', 'Revise the withheld draft.'),
                                            (None, 'Revise the withheld draft.')])
def test_hold_nudge_normalization(runtime, nudge, expected):
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: {'hold': True, 'nudge': nudge}]
    admission.begin_turn(agent)
    rows = []
    assert admission.evaluate_candidate(agent, 'raw', rows)[1]
    assert rows[-1]['content'] == admission.HELD_NOTICE + '\n\n' + expected


@pytest.mark.parametrize('opt_in', [1, 'yes', None])
def test_truthy_nonboolean_opt_in_does_not_admit_background(runtime, opt_in):
    agent, manager = runtime
    def guard(**kwargs):
        pytest.fail('opt-in must be literal True')
    guard.include_background = opt_in
    agent.platform = 'cron'
    manager._hooks[admission.HOOK] = [guard]
    admission.begin_turn(agent)
    assert not agent._final_admission.callbacks


@pytest.mark.parametrize('gated,changed', [(True, True), (True, False), (False, True)])
def test_recovery_tail_preserves_unrejected_carriers(runtime, gated, changed):
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: None] if gated else []
    admission.begin_turn(agent)
    raw, final = 'raw', ('safe' if changed else 'raw')
    rows = [{'role': 'assistant', 'content': raw, 'display_kind': 'hidden', 'reasoning': 'carrier'}]
    agent._hold_stream = True
    _store_rewrite_on_tail(agent, rows, raw, final)
    if gated and changed:
        assert rows == [{'role': 'assistant', 'content': 'safe'}]
    else:
        assert rows[0]['reasoning'] == 'carrier'
        assert rows[0]['content'] == final


@pytest.mark.parametrize('error', ['raw', 'other'])
def test_outer_settlement_gates_even_recorded_transform_and_mirrors_only_matching_error(runtime, error):
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: {'replace': 'safe'}]
    admission.begin_turn(agent)
    agent._current_turn_id = 'turn'
    agent._llm_output_transform = ('turn', False, None)
    result = {'final_response': 'raw', 'error': error, 'pre_transform_response': 'raw'}
    settle_held_final(agent, result)
    assert result['final_response'] == 'safe'
    assert result['error'] == ('safe' if error == 'raw' else 'other')
    assert result['response_transformed'] is True
    assert result['pre_transform_response'] is None


def test_outer_accepted_text_does_not_claim_rewrite(runtime):
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: None]
    admission.begin_turn(agent)
    agent._current_turn_id = 'turn'
    agent._llm_output_transform = ('turn', False, None)
    result = {'final_response': 'accepted', 'error': 'other'}
    settle_held_final(agent, result)
    assert result == {'final_response': 'accepted', 'error': 'other'}


@pytest.mark.parametrize('previously_transformed', [False, True])
def test_recorded_transform_keeps_existing_metadata_and_admits_changed_text(runtime, previously_transformed):
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: None]
    admission.begin_turn(agent)
    agent._llm_output_transform = ('turn', previously_transformed, 'pre')
    assert apply_llm_output_transform(agent, 'accepted', turn_id='turn') == ('accepted', previously_transformed, 'pre')
    manager._hooks[admission.HOOK].clear()
    agent._final_admission.callbacks = (lambda **kw: {'replace': 'safe'},)
    assert apply_llm_output_transform(agent, 'raw', turn_id='turn') == ('safe', True, 'pre')
