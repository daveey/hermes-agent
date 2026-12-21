"""MCP connector latency must not gate Desktop's local gateway readiness."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway import run, run_bootstrap


@pytest.mark.parametrize("isolated_worker", [False, True])
def test_startup_returns_while_discovery_is_blocked(monkeypatch, isolated_worker):
    async def scenario():
        discovery_started = asyncio.Event()
        release = asyncio.Event()
        discovery_finished = asyncio.Event()
        order = []

        async def start():
            order.append("ready")
            return True

        async def discover(config):
            order.append("discovery")
            discovery_started.set()
            try:
                await release.wait()
            finally:
                discovery_finished.set()

        monkeypatch.setattr(run, "_discover_gateway_mcp_tools", discover)
        runner = SimpleNamespace(start=start, config=object(), should_exit_cleanly=False, _running=True)
        try:
            verdict = await asyncio.wait_for(
                run_bootstrap._start_gateway_run_runner(runner, [False], isolated_worker=isolated_worker),
                timeout=5,
            )
            assert verdict is None
            if isolated_worker:
                assert order == ["ready"]
                assert not discovery_started.is_set()
            else:
                await asyncio.wait_for(discovery_started.wait(), timeout=5)
                assert order == ["ready", "discovery"]
                assert not discovery_finished.is_set()
        finally:
            release.set()
            if discovery_started.is_set():
                await asyncio.wait_for(discovery_finished.wait(), timeout=5)

    asyncio.run(scenario())


@pytest.mark.parametrize("start_result", [False, True])
def test_failed_or_clean_start_does_not_run_discovery(monkeypatch, start_result):
    async def scenario():
        async def start():
            return start_result

        discover = Mock(side_effect=AssertionError("discovery must not start"))
        shutdown_health = Mock()
        monkeypatch.setattr(run, "_discover_gateway_mcp_tools", discover)
        monkeypatch.setattr(run, "_shutdown_gateway_health_export", shutdown_health)
        runner = SimpleNamespace(
            start=start, config=object(), should_exit_cleanly=True, _running=False,
            exit_reason=None, exit_code=None,
        )
        assert await run_bootstrap._start_gateway_run_runner(runner, [False]) is start_result
        discover.assert_not_called()
        shutdown_health.assert_called_once_with(runner)

    asyncio.run(scenario())


def test_discovery_exception_is_nonfatal(monkeypatch):
    async def scenario():
        finished = asyncio.Event()

        async def start():
            return True

        async def discover(config):
            try:
                raise RuntimeError("connector unavailable")
            finally:
                finished.set()

        monkeypatch.setattr(run, "_discover_gateway_mcp_tools", discover)
        runner = SimpleNamespace(start=start, config=object(), should_exit_cleanly=False, _running=True)
        assert await run_bootstrap._start_gateway_run_runner(runner, [False]) is None
        await asyncio.wait_for(finished.wait(), timeout=5)

    asyncio.run(scenario())
