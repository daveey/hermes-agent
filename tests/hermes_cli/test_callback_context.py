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


@pytest.mark.parametrize('asynchronous,failure,reason', [
    (False, RuntimeError, 'metadata unavailable'), (True, RuntimeError, 'metadata unavailable'),
    (False, TimeoutError, 'metadata unavailable'), (True, TimeoutError, 'timed out'),
])
def test_raising_timeout_metadata_fails_closed_without_context_leak(monkeypatch, asynchronous, failure, reason):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, '_resolve_hook_callback_timeout', lambda: 0.1)
    class Guard:
        @property
        def hermes_hook_timeout(self):
            raise failure('metadata unavailable')

        def __call__(self, **kwargs):
            pytest.fail('must not execute a guard with failed metadata')
    manager._hooks['pre_tool_call'] = [Guard()]
    result = (asyncio.run(manager.ainvoke_hook('pre_tool_call')) if asynchronous
              else manager.invoke_hook('pre_tool_call'))
    assert result[0]['action'] == 'block'
    assert reason in result[0]['message']
    assert dispatch.current_hook_call() is None
