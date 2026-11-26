"""Task-pin input matrix, separated from lifecycle routing to retain bounded file gates.

Keep the same fresh authenticated adopted-worker fixture per case; sharing a
mutable board or increasing the file timeout would hide setup/custody regressions.
"""
import pytest

from tests.tools import test_kanban_delegation_no_pin as support

# Pytest resolves fixture dependencies in the collecting module, not the producer.
worker = support.worker
native = support.native
effects = support.effects
CALLERS = support.CALLERS
PINS = support.PINS
_refused = support._refused


@CALLERS
@pytest.mark.parametrize("pin", PINS)
@pytest.mark.parametrize("allow", [False, True])
def test_pins_refused_before_any_effect(native, effects, monkeypatch, caller, pin, allow):
    monkeypatch.setattr("tools.delegate_tool_config._get_allow_task_model", lambda: allow)
    assert _refused(caller(native, [{"goal": "do the task fully"}, pin]))
    assert effects.calls == []
