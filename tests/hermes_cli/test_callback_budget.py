"""Real dispatch owns finite per-callback budgets and task-local call context."""
import asyncio
import threading
import time

import pytest

from hermes_cli import plugins, plugins_dispatch as dispatch


def test_declared_budget_and_cleanup(monkeypatch):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, "_resolve_hook_callback_timeout", lambda: 0.001)
    seen = []

    def guard(**kwargs):
        call = dispatch.current_hook_call()
        seen.append((call.hook_name, call.timeout))
        time.sleep(0.02)  # health: allow HX013 -- delay deliberately exceeds the configured default to prove callback override

    guard.hermes_hook_timeout = 0.2
    manager._hooks["pre_tool_call"] = [guard]
    assert manager.invoke_hook("pre_tool_call", tool_call_id="one") == []
    assert seen == [("pre_tool_call", 0.2)]
    assert dispatch.current_hook_call() is None
    assert not manager._hook_timeout_suppressed_until


@pytest.mark.parametrize("invalid", [0, -1, True, "30", float("nan"), float("inf")])
def test_invalid_budget_cannot_disable_guard_timeout(monkeypatch, invalid):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, "_resolve_hook_callback_timeout", lambda: 0.01)
    release, finished = threading.Event(), threading.Event()

    def guard(**kwargs):
        try:
            release.wait(2)
        finally:
            finished.set()

    guard.hermes_hook_timeout = invalid
    manager._hooks["pre_tool_call"] = [guard]
    try:
        assert manager.invoke_hook("pre_tool_call")[0]["action"] == "block"
        assert manager.invoke_hook("pre_tool_call")[0]["action"] == "block"
        assert dispatch.current_hook_call() is None
    finally:
        release.set()
        assert finished.wait(2)


def test_async_and_nested_context(monkeypatch):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, "_resolve_hook_callback_timeout", lambda: 0.001)
    observed = []

    def inner(**kwargs):
        observed.append(dispatch.current_hook_call().hook_name)

    async def outer(**kwargs):
        call = dispatch.current_hook_call()
        manager.invoke_hook("subagent_stop")
        assert dispatch.current_hook_call() is call
        await asyncio.sleep(0.01)  # health: allow HX013 -- delay deliberately exceeds the configured default to prove async override
        observed.append(call.timeout)

    outer.hermes_hook_timeout = 0.2
    manager._hooks.update(pre_tool_call=[outer], subagent_stop=[inner])
    assert asyncio.run(manager.ainvoke_hook("pre_tool_call")) == []
    assert observed == ["subagent_stop", 0.2]
    assert dispatch.current_hook_call() is None


@pytest.mark.parametrize('declared', [601, 10 ** 500])
def test_declared_budget_is_hard_capped(monkeypatch, declared):
    manager = plugins.PluginManager()
    def guard(**kwargs):
        call = dispatch.current_hook_call()
        assert call.timeout == 600
        assert 0 < call.deadline - time.monotonic() <= 600
        return {'checked': True}
    guard.hermes_hook_timeout = declared
    manager._hooks['pre_tool_call'] = [guard]
    assert manager.invoke_hook('pre_tool_call') == [{'checked': True}]


def test_async_timeout_exception_and_sync_callback_cleanup(monkeypatch):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, '_resolve_hook_callback_timeout', lambda: 0.01)
    cleaned = []
    async def hung(**kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append(dispatch.current_hook_call().hook_name)
    async def bad(**kwargs):
        raise ValueError('guard unavailable')
    def sync_bad(**kwargs):
        assert dispatch.current_hook_call().hook_name == 'pre_tool_call'
        raise ValueError('sync guard unavailable')
    async def run():
        for guard in (hung, bad, sync_bad):
            manager._hooks['pre_tool_call'] = [guard]
            assert (await manager.ainvoke_hook('pre_tool_call'))[0]['action'] == 'block'
            assert dispatch.current_hook_call() is None
    asyncio.run(run())
    assert cleaned == ['pre_tool_call']


def test_caller_thread_hooks_remain_unbounded_and_report_no_deadline(monkeypatch):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, '_resolve_hook_callback_timeout', lambda: 0.2)
    caller = threading.get_ident()
    def guard(**kwargs):
        call = dispatch.current_hook_call()
        assert call.timeout == 0 and call.deadline is None
        assert threading.get_ident() == caller
        return 'observed'
    manager._hooks['subagent_stop'] = [guard]
    assert manager.invoke_hook('subagent_stop') == ['observed']
    assert asyncio.run(manager.ainvoke_hook('subagent_stop')) == ['observed']
    async def observer(**kwargs):
        call = dispatch.current_hook_call()
        assert call.timeout == 0 and call.deadline is None
        return 'observed'
    manager._hooks['subagent_stop'] = [observer]
    assert asyncio.run(manager.ainvoke_hook('subagent_stop')) == ['observed']
    assert dispatch.current_hook_call() is None


def test_gate_remains_bounded_when_global_timeout_disabled(monkeypatch):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, '_resolve_hook_callback_timeout', lambda: 0)
    seen = []
    def guard(**kwargs):
        seen.append(dispatch.current_hook_call().timeout)
    manager._hooks['pre_final_gate'] = [guard]
    assert manager.invoke_hook('pre_final_gate') == []
    assert seen == [30]


@pytest.mark.parametrize('invalid', [0, -1, True, '30', float('nan'), float('inf')])
def test_invalid_declaration_retains_effective_default(monkeypatch, invalid):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, '_resolve_hook_callback_timeout', lambda: 0.123)
    def guard(**kwargs):
        assert dispatch.current_hook_call().timeout == 0.123
        return 'observed'
    guard.hermes_hook_timeout = invalid
    manager._hooks['pre_tool_call'] = [guard]
    assert manager.invoke_hook('pre_tool_call') == ['observed']


@pytest.mark.parametrize('hook,default,expected', [('pre_tool_call', 0, 0), ('pre_final_gate', 0.123, 0.123)])
def test_global_disable_and_gate_positive_default(monkeypatch, hook, default, expected):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, '_resolve_hook_callback_timeout', lambda: default)
    def guard(**kwargs):
        assert dispatch.current_hook_call().timeout == expected
        assert (dispatch.current_hook_call().deadline is None) is (expected == 0)
        return 'observed'
    manager._hooks[hook] = [guard]
    assert manager.invoke_hook(hook) == ['observed']


def test_async_safe_worker_never_invokes_callbacks(monkeypatch):
    manager = plugins.PluginManager()
    def guard(**kwargs):
        pytest.fail('safe worker must not execute plugin callback')
    manager._hooks['pre_tool_call'] = [guard]
    monkeypatch.setattr('agent.safe_worker_policy.safe_worker_enabled', lambda: True)
    assert asyncio.run(manager.ainvoke_hook('pre_tool_call')) == []


def test_bounded_sync_callback_on_async_path_does_not_block_loop(monkeypatch):
    manager = plugins.PluginManager()
    monkeypatch.setattr(plugins, '_resolve_hook_callback_timeout', lambda: 0.2)
    release = threading.Event()
    async def run():
        loop, entered = asyncio.get_running_loop(), asyncio.Event()
        def guard(**kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(2)
        manager._hooks['pre_tool_call'] = [guard]
        task = asyncio.create_task(manager.ainvoke_hook('pre_tool_call'))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            release.set()
            assert await task == []
        finally:
            release.set()
            await task
    asyncio.run(run())
