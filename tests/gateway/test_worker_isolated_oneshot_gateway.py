"""Regression tests for ``.worker-isolated-run-v1`` ephemeral gateway fast-path & cold-start WS readiness."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway import run_bootstrap, run_idle_exit, run_runtime
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.control_socket import query_gateway_control
from gateway.runtime_bootstrap import TicketStore
from hermes_cli import gateway_client


def _write_isolated_marker(home: Path) -> Path:
    marker = home / run_bootstrap.WORKER_ISOLATED_RUN_MARKER
    marker.write_bytes(run_bootstrap.WORKER_ISOLATED_RUN_PAYLOAD)
    return marker


def test_is_worker_isolated_home_validates_regular_exact_marker(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    assert run_bootstrap.is_worker_isolated_home(home) is False

    marker = _write_isolated_marker(home)
    assert run_bootstrap.is_worker_isolated_home(home) is True

    marker.write_bytes(b"wrong-payload\n")
    assert run_bootstrap.is_worker_isolated_home(home) is False

    marker.unlink()
    target = tmp_path / "outside-marker"
    target.write_bytes(run_bootstrap.WORKER_ISOLATED_RUN_PAYLOAD)
    marker.symlink_to(target)
    assert run_bootstrap.is_worker_isolated_home(home) is False


def test_isolated_worker_idle_exit_defaults_to_3s_and_skips_non_oneshot_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("gateway.run._load_gateway_config", dict)

    runner = SimpleNamespace(
        _running=True,
        _draining=False,
        _idle_exit_clients=0,
        _idle_exit_last_activity=0.0,
        session_ticket_store=None,
        session_authorities=None,
        adapters={Platform.LOCAL: object()},
        _profile_adapters={},
        _profile_failed_platforms={},
        _failed_platforms={},
        config=SimpleNamespace(platforms={}),
        _active_work_count=lambda: 0,
        _scale_to_zero_has_live_background_work=lambda: False,
    )

    assert run_idle_exit.idle_exit_seconds(runner) == 600.0
    _write_isolated_marker(home)
    assert run_idle_exit.idle_exit_seconds(runner) == 3.0

    monkeypatch.setattr("gateway.run._load_gateway_config", lambda: {"gateway": {"unmanaged_idle_exit_seconds": 7}})
    assert run_idle_exit.idle_exit_seconds(runner) == 7.0

    # Isolated worker busy_reason skips cron/kanban/store-gate probes while honoring ledger/work checks.
    monkeypatch.setattr(run_idle_exit, "_ledger_busy", lambda _r, *_a: None)
    monkeypatch.setattr(
        run_idle_exit,
        "_cron_busy",
        lambda _homes: (_ for _ in ()).throw(AssertionError("_cron_busy should not run")),
    )
    monkeypatch.setattr(
        run_idle_exit,
        "_kanban_busy",
        lambda: (_ for _ in ()).throw(AssertionError("_kanban_busy should not run")),
    )
    monkeypatch.setattr(
        run_idle_exit,
        "_store_gates_busy",
        lambda _homes: (_ for _ in ()).throw(AssertionError("_store_gates_busy should not run")),
    )
    assert run_idle_exit.busy_reason(runner, window=0.1, count_clients=False) is None


@pytest.mark.asyncio
@pytest.mark.platforms("linux", "macos")
async def test_control_socket_withholds_tickets_until_ws_listener_is_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile
    import shutil

    short_root = Path(tempfile.mkdtemp(prefix="hw-")).resolve()
    home = short_root / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HERMES_HOME", str(home))
    try:
        api_stop = asyncio.Event()
        api_task = asyncio.create_task(api_stop.wait())
        api_server = SimpleNamespace(started=False)
        descriptor = {
            "runtime_protocol": 1,
            "state": "starting",
            "instance_id": "inst-1",
            "authority_epoch": 1,
            "served_profiles": [{"home": str(home), "profile_id": str(home)}],
            "capabilities": [],
            "api_origin": "http://127.0.0.1:9999",
        }
        runner = SimpleNamespace(
            _running=True,
            _draining=False,
            session_runtime_descriptor=descriptor,
            session_ticket_store=TicketStore("inst-1", frozenset({str(home)})),
            session_api=SimpleNamespace(task=api_task, server=api_server),
            config=SimpleNamespace(multiplex_profiles=False),
        )
        control_server = await run_bootstrap._start_gateway_start_control_socket(runner)
        assert control_server is not None
        try:
            params = {"profile_id": str(home), "instance_id": "inst-1", "purpose": "interactive"}
            # 1. While starting, session-ticket is refused.
            assert await asyncio.to_thread(query_gateway_control, home, "session-ticket", params=params) is None

            # 2. Even if descriptor says ready, unstarted session_api.server blocks ticket issuance & ready publish.
            with pytest.raises(RuntimeError, match="gateway stopped before session API readiness"):
                run_runtime.publish_gateway_runtime_ready(runner)
            descriptor["state"] = "ready"
            assert await asyncio.to_thread(query_gateway_control, home, "session-ticket", params=params) is None

            # 3. Once session_api.server.started is True and publish_gateway_runtime_ready runs, tickets mint.
            descriptor["state"] = "starting"
            api_server.started = True
            monkeypatch.setattr("gateway.session_hosted_service.start_ready_hosted_services", lambda _r: None)
            run_runtime.publish_gateway_runtime_ready(runner)
            grant = await asyncio.to_thread(query_gateway_control, home, "session-ticket", params=params)
            assert isinstance(grant, dict) and isinstance(grant.get("ticket"), str) and grant["ticket"]
        finally:
            api_stop.set()
            api_task.cancel()
            await control_server.stop()
    finally:
        shutil.rmtree(short_root, ignore_errors=True)


@pytest.mark.asyncio
async def test_connect_gateway_uses_45s_ws_open_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class _FakeWS:
        subprotocol = gateway_client.GATEWAY_WS_PROTOCOL
        state = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    def fake_connect(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return _FakeWS()

    monkeypatch.setenv("HERMES_TUI_GATEWAY_URL", "ws://127.0.0.1:18765/api/ws")
    monkeypatch.setattr("websockets.asyncio.client.connect", fake_connect)
    assert gateway_client.DEFAULT_WS_OPEN_TIMEOUT == 45
    async with gateway_client.connect_gateway():
        pass
    assert captured["open_timeout"] == 45
    assert captured["proxy"] is None


@pytest.mark.asyncio
async def test_virgin_isolated_worker_authority_skips_legacy_recovery_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway import session_authority

    home = tmp_path / "isolated-home"
    home.mkdir(mode=0o700)
    _write_isolated_marker(home)

    recover_calls: list[int] = []
    persistence = SimpleNamespace(
        scope=SimpleNamespace(hermes_home_key=str(home)),
        runtime=SimpleNamespace(begin_epoch=lambda instance_id: 1),
        admissions=SimpleNamespace(recover=lambda epoch: recover_calls.append(epoch)),
    )
    runner = SimpleNamespace(session_store=SimpleNamespace())
    monkeypatch.setattr("gateway.session_cron.bind_owner", lambda _a: None)
    monkeypatch.setattr("gateway.session_detached.watch_routes", lambda _r, _s: None)
    monkeypatch.setattr(
        session_authority,
        "backfill_legacy_session_owners",
        lambda _p: (_ for _ in ()).throw(AssertionError("should skip owner backfill on virgin epoch 1")),
    )

    auth = await session_authority.initialize_session_authority(
        runner, profile_id=str(home), instance_id="inst-1", persistence=persistence
    )
    assert auth.epoch == 1
    assert recover_calls == []

    # Second epoch (e.g. in-slot failover reuse) still recovers admissions.
    persistence.runtime = SimpleNamespace(begin_epoch=lambda instance_id: 2)
    monkeypatch.setattr(session_authority, "backfill_legacy_session_owners", lambda _p: 0)
    monkeypatch.setattr(session_authority, "backfill_compression_created_sources", lambda _p: 0)
    monkeypatch.setattr("gateway.session_unattended_unknown.settle_recovered_unattended", lambda _p, _e: None)
    monkeypatch.setattr("gateway.session_local_recovery.release_handed_off_receipts", lambda _p, epoch: None)
    monkeypatch.setattr("gateway.session_bot.release_superseded_bot_chat_at_boot", lambda _p, _s: None)

    async def _noop_recover(*_a, **_kw):
        return {}

    monkeypatch.setattr("gateway.session_local_startup.recover_local_sessions_async", _noop_recover)
    auth2 = await session_authority.initialize_session_authority(
        runner, profile_id=str(home), instance_id="inst-2", persistence=persistence
    )
    assert auth2.epoch == 2
    assert recover_calls == [2]


@pytest.mark.asyncio
async def test_isolated_worker_start_gateway_skips_heavy_subsystems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile
    import shutil
    import hermes_startup_watchdog as watchdog

    short_root = Path(tempfile.mkdtemp(prefix="hiso-")).resolve()
    home = short_root / "home"
    home.mkdir(mode=0o700)
    _write_isolated_marker(home)
    (home / "config.yaml").write_text("gateway:\n  unmanaged_idle_exit_seconds: 1\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HOME", str(short_root))
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(short_root / "locks"))

    forbidden = []
    monkeypatch.setattr(run_bootstrap, "_start_gateway_start_cron_and_housekeeping",
                        lambda _r: forbidden.append("cron_housekeeping"))
    monkeypatch.setattr(run_bootstrap, "preload_stop_path_modules",
                        lambda: forbidden.append("preload_stop_path_modules"))
    monkeypatch.setattr("gateway.run._discover_gateway_mcp_tools",
                        lambda _c: forbidden.append("mcp_discovery"))

    cfg = GatewayConfig()
    cfg.platforms[Platform.TELEGRAM] = PlatformConfig(enabled=True, token="fake-token")

    observed_ready: dict = {}

    async def verify_and_stop(runner):
        assert handle is not None and handle.disarmed
        assert runner._gateway_loop is asyncio.get_running_loop()
        observed_ready["state"] = runner.session_runtime_descriptor.get("state")
        observed_ready["platforms"] = list(runner.config.platforms.keys())
        observed_ready["adapters"] = list(runner.adapters.keys())
        observed_ready["idle_armed"] = any(
            getattr(t, "get_name", lambda: "")() == "supervised:unmanaged_idle_exit_watcher"
            for t in asyncio.all_tasks()
        )

    monkeypatch.setattr(run_runtime, "wait_gateway_runtime", verify_and_stop)
    monkeypatch.delenv(watchdog.ENV_STARTUP_WATCHDOG, raising=False)
    watchdog._reset_for_tests()
    handle = watchdog.arm_startup_watchdog(timeout_s=60)
    try:
        verdict = await asyncio.wait_for(run_bootstrap.start_gateway(cfg, idle_exit=True), timeout=30.0)
        assert verdict is True
        assert forbidden == []
        assert observed_ready["state"] == "ready"
        assert observed_ready["platforms"] == []
        assert observed_ready["adapters"] == []
    finally:
        watchdog._reset_for_tests()
        if handle is not None:
            handle.join(timeout=2)
        shutil.rmtree(short_root, ignore_errors=True)
