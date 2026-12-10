"""SIGUSR1 (systemd ``ExecReload`` / ``hermes gateway restart``) is a graceful restart, and the
gateway says so in its log when the signal lands (#117267)."""

from __future__ import annotations

import logging
import signal
from unittest.mock import Mock

import pytest

import gateway.run as gateway_run
from gateway.config import GatewayConfig


class _AbortedStartupRunner:
    """Aborts before running mode so start_gateway() returns right after installing signal handlers."""

    def __init__(self, config):
        # The unified bootstrap builds the session authority against the runner's real store
        # and stops it on every exit path (same shape as test_startup_restart_race.py).
        from gateway.session import SessionStore
        from hermes_constants import get_hermes_home
        self.session_store = SessionStore(get_hermes_home() / 'sessions', config)
        self._session_db = self.persistence = self.session_store._scoped_persistence()
        self._draining = False
        self.config = config
        self.adapters = {}
        self._running = False
        self._restart_requested = False
        self._restart_via_service = False
        self.should_exit_cleanly = True
        self.should_exit_with_failure = False
        self.exit_reason = None
        self.exit_code = None
        self.restart_calls = []

    async def start(self):
        return False

    async def wait_for_shutdown(self):
        return None

    async def stop(self):
        self.session_store.close_all_db_handles()

    def request_restart(self, *, detached=False, via_service=False):
        self.restart_calls.append({"detached": detached, "via_service": via_service})
        return True

    def _active_work_count(self):
        return 0


@pytest.mark.asyncio
async def test_sigusr1_handler_installed_by_start_gateway_logs_graceful_restart(tmp_path, monkeypatch, caplog):
    from functools import partial
    from hermes_cli import web_server_lifecycle
    timer = Mock()
    monkeypatch.setattr(web_server_lifecycle, "SignalSelfDrain", partial(
        web_server_lifecycle.SignalSelfDrain, timer_factory=Mock(return_value=timer)))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for target, value in (
        ("gateway.status.get_running_pid", lambda: None),
        ("gateway.status.acquire_gateway_runtime_lock", lambda: True),
        ("gateway.status.write_pid_file", lambda: None),
        ("gateway.status.remove_pid_file", lambda: None),
        ("gateway.status.release_gateway_runtime_lock", lambda: None),
        ("tools.skills_sync.sync_skills", lambda quiet=True: None),
        ("hermes_logging.setup_logging", lambda hermes_home, mode: None),
        ("tools.mcp.lifecycle.shutdown_mcp_servers", lambda: None),
    ):
        monkeypatch.setattr(target, value)
    runners = []

    def make_runner(config):
        runners.append(_AbortedStartupRunner(config))
        return runners[-1]

    monkeypatch.setattr(gateway_run, "GatewayRunner", make_runner)

    import asyncio
    loop = asyncio.get_running_loop()
    installed = {}
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, handler, *args: installed.update({sig: (handler, args)}))

    await gateway_run.start_gateway(config=GatewayConfig(), replace=False, verbosity=None)

    handler, args = installed[signal.SIGUSR1]
    try:
        with caplog.at_level(logging.INFO, logger="gateway.drain_control"):
            handler(*args)
        assert runners[0].restart_calls == []
        assert runners[0]._signal_self_drain
        assert runners[0]._draining
        assert "300s total cap" in caplog.text
        await runners[0]._signal_drain_quiesce_task
        await runners[0]._signal_drain._task
        await runners[0]._signal_drain_stop_task
    finally:
        runners[0]._signal_drain.close()


@pytest.fixture(autouse=True)
def physical_quota_home(tmp_path, monkeypatch):
    # The quota startup gate uses the physical account HOME, not HERMES_HOME.
    monkeypatch.setenv('HOME', str(tmp_path))

