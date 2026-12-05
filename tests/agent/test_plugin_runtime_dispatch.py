"""The authorized executor binds control for inline and registry-backed tools alike."""
import json
import threading
from types import SimpleNamespace

import pytest

from agent import tool_executor
from agent.runtime_scope import bind_state
from hermes_cli.plugin_runtime import poll_tool_control
from hermes_scope import Principal, Scope
from tools import context


@pytest.mark.parametrize("hosted", [False, True])
def test_authorized_invocation_keeps_hosted_refusal_and_control(monkeypatch, hosted):
    # Leave policy ordering and real dispatch context intact; unrelated UI/approval
    # preparation is not what this inline, non-command test exercises.
    monkeypatch.setattr(tool_executor, "_pre_tool_block", lambda agent, ref: (None, ref.args))
    monkeypatch.setattr(tool_executor, "_begin_tool_execution", lambda *args: None)
    from agent import terminal_approval_batch, activity_tracking
    monkeypatch.setattr(terminal_approval_batch, "prepare_current_terminal", lambda ref: None)
    monkeypatch.setattr(activity_tracking, "run_with_activity_heartbeat", lambda agent, name, callback: callback())
    agent = SimpleNamespace(tool_progress_callback=None,
                            _tool_guardrails=SimpleNamespace(before_call=lambda *args: SimpleNamespace(allows_execution=True)))
    state = SimpleNamespace(args={}, data_use=None, blocked=False)
    ref = tool_executor._ToolCallRef("terminal", {}, "task", "call", [])
    scope = Scope("tenant", "agent", Principal("actor"), owner=Principal("actor"), can_administer=False) if hosted else Scope(
        "local", "/example-profile", Principal("actor"))
    tid = threading.get_ident()
    def execute(args):
        context.request_yield(tid)
        assert poll_tool_control() == "yield"
        context.set_interrupt(True, tid)
        assert poll_tool_control() == "stop"
        return json.dumps("observed")
    try:
        with bind_state(scope, secrets={}, terminal=False):
            result = tool_executor._dispatch_authorized_once(
                agent, state, ref, execute=execute, scope_block=None, display_index=None,
                begin_execution=None, authorization_gate=None)
            assert json.loads(result) == "observed"
        with pytest.raises(RuntimeError, match="bound synchronous"):
            poll_tool_control()
    finally:
        context.set_interrupt(False, tid)
