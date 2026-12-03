"""A replacement cannot authorize text that another final gate rejected."""
import pytest

from agent.final_admission import runtime as admission
from tests.agent import test_final_admission_controls as helpers

runtime = helpers.runtime


def test_hold_is_not_overridden_by_another_gates_replacement(runtime):
    agent, manager = runtime
    manager._hooks[admission.HOOK] = [lambda **kw: {'hold': True}, lambda **kw: {'replace': 'other'}]
    admission.begin_turn(agent)
    assert admission.evaluate_candidate(agent, 'raw', [])[1] is True
    assert admission.terminal_text(agent, 'raw') == admission.WITHHELD


def test_replacement_is_checked_by_all_gates_before_release(runtime):
    agent, manager = runtime
    seen = []
    def replaces(final_response, **kwargs):
        return {'replace': 'FORBIDDEN replacement'} if final_response == 'raw' else None
    def vetoes(final_response, **kwargs):
        seen.append(final_response)
        return {'hold': True} if 'FORBIDDEN' in final_response else None
    manager._hooks[admission.HOOK] = [replaces, vetoes]
    admission.begin_turn(agent)
    assert admission.terminal_text(agent, 'raw') == admission.WITHHELD
    assert seen == ['raw', 'FORBIDDEN replacement']


def test_replacement_cycles_are_bounded_and_withheld(runtime):
    agent, manager = runtime
    calls = []
    def toggles(final_response, **kwargs):
        calls.append(final_response)
        return {'replace': 'B' if final_response == 'A' else 'A'}
    manager._hooks[admission.HOOK] = [toggles]
    admission.begin_turn(agent)
    assert admission.terminal_text(agent, 'A') == admission.WITHHELD
    assert len(calls) == 3


@pytest.mark.parametrize('second', ['safe', 'safer'])
def test_replacement_chain_can_converge_inside_finite_budget(runtime, second):
    agent, manager = runtime
    calls = []
    def settles(final_response, hold_budget, **kwargs):
        calls.append((final_response, hold_budget))
        if final_response == 'raw':
            return {'replace': 'safe'}
        if final_response == 'safe' and second != 'safe':
            return {'replace': second}
    manager._hooks[admission.HOOK] = [settles]
    admission.begin_turn(agent)
    assert admission.evaluate_candidate(agent, 'raw', []) == (second, False)
    assert calls[0][1] == 2 and all(budget == 0 for _, budget in calls[1:])
    before = list(calls)
    assert admission.terminal_text(agent, second) == second
    assert calls == before
