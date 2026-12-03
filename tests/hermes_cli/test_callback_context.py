"""Callback context exposes only the budget actually enforced by each path."""
import asyncio
import time
from dataclasses import FrozenInstanceError

import pytest
from hermes_cli import plugins, plugins_dispatch as dispatch


@pytest.mark.parametrize('asynchronous', [False, True])
@pytest.mark.parametrize('hook,default,expected', [
    ('pre_tool_call', 0.123, 0.123), ('pre_final_gate', 0, 30),
    ('subagent_stop', 0.123, 0),
])
def test_effective_context_deadline_and_immutability(monkeypatch, asynchronous, hook, default, expected):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, '_resolve_hook_callback_timeout', lambda: default)
    def observe():
        call = dispatch.current_hook_call()
        with pytest.raises(FrozenInstanceError):
            call.timeout = 9
        remaining = None if call.deadline is None else call.deadline - time.monotonic()
        return call.hook_name, call.timeout, remaining
    def sync_callback(**kwargs):
        return observe()
    async def async_callback(**kwargs):
        return observe()
    manager._hooks[hook] = [async_callback if asynchronous else sync_callback]
    result = asyncio.run(manager.ainvoke_hook(hook)) if asynchronous else manager.invoke_hook(hook)
    assert len(result) == 1
    name, timeout, remaining = result[0]
    assert name == hook and timeout == expected
    if expected:
        assert remaining is not None and 0 < remaining <= expected
    else:
        assert remaining is None
    assert dispatch.current_hook_call() is None
