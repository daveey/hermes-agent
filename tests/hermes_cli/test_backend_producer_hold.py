"""Warm standby: background producers pause/resume reversibly; admission and the final drain are untouched."""

import asyncio
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import backend_retirement, web_server_app


@pytest.fixture
def producers(monkeypatch):
    """Patch the lifespan's collaborators; record every producer start/stop."""
    from hermes_cli import web_server
    from tui_gateway import methods_groups, server as tui_server, startup_resume
    from hermes_cli import free_tier_bootstrap

    log = {"resume": [], "cron": [], "loops": []}

    def loop(name):
        async def run(*_args, **_kwargs):
            log["loops"].append(name)
            await asyncio.Event().wait()
        return run

    def resume(*, stop=None):
        log["resume"].append(stop)

    def cron(stop, interval=60):
        log["cron"].append(stop)

    monkeypatch.delenv("HERMES_TEST_ISOLATION", raising=False)
    monkeypatch.setattr(startup_resume, "start_startup_resume_sweep", resume)
    monkeypatch.setattr(web_server, "_start_desktop_cron_ticker", cron)
    monkeypatch.setattr(web_server, "_dashboard_selftest_loop", loop("selftest"))
    monkeypatch.setattr(web_server, "_auto_archive_ticker_loop", loop("archive"))
    monkeypatch.setattr(web_server_app, "run_reaper", loop("reaper"))
    monkeypatch.setattr(web_server, "_eager_reconcile_own_session_db", lambda: None)
    monkeypatch.setattr(web_server, "_warm_gateway_module", lambda: None)
    monkeypatch.setattr(web_server, "_terminate_desktop_managed_gateway", lambda: None)
    monkeypatch.setattr(web_server, "_release_ssh_runtime_marker", lambda: None, raising=False)
    monkeypatch.setattr(methods_groups, "start_hosted_room_service", lambda: None)
    monkeypatch.setattr(methods_groups, "stop_hosted_room_service", lambda timeout=0: None)
    monkeypatch.setattr(tui_server, "install_tui_message_injector", lambda: None)
    monkeypatch.setattr(free_tier_bootstrap, "start_background_bootstrap", lambda: None)
    monkeypatch.setattr("hermes_cli.local_runtime.bootstrap.ensure_local_runtime", lambda cfg: None)
    monkeypatch.setattr("hermes_cli.local_runtime.bootstrap.shutdown_local_runtime", lambda: None)
    monkeypatch.setattr("hermes_cli.process_identity.is_desktop_owned_backend", lambda: True)
    return log


def _settle(predicate):
    async def wait():
        for _ in range(200):
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not reached")
    return wait()


@pytest.mark.asyncio
async def test_hold_stops_producers_and_resume_restarts_a_fresh_set(producers):
    app = FastAPI()
    async with web_server_app.standalone_lifespan(app):
        await _settle(lambda: sorted(producers["loops"]) == ["archive", "reaper", "selftest"])
        first_stops = [producers["resume"][0], producers["cron"][0]]
        assert not any(stop.is_set() for stop in first_stops)

        app.state.pause_background()
        assert all(stop.is_set() for stop in first_stops)
        app.state.pause_background()  # idempotent

        assert app.state.resume_background() is True
        await _settle(lambda: len(producers["loops"]) == 6)
        assert len(producers["resume"]) == 2 and len(producers["cron"]) == 2
        second_stops = [producers["resume"][1], producers["cron"][1]]
        assert second_stops[0] is not first_stops[0] and not any(stop.is_set() for stop in second_stops)
        assert app.state.resume_background() is True  # resume while running does not duplicate
        assert len(producers["resume"]) == 2

        # The final drain is irreversible: producers stop and never come back.
        app.state.quiesce_background()
        assert all(stop.is_set() for stop in second_stops)
        assert app.state.resume_background() is False
        assert len(producers["resume"]) == 2


def test_hold_route_leaves_admission_open_and_cannot_undo_commit(monkeypatch):
    from hermes_cli import web_server

    fence = backend_retirement.RetirementFence()
    monkeypatch.setattr(backend_retirement, "retirement", fence)
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "hold-token")
    monkeypatch.setattr(web_server.app.state, "gateway_runner", None, raising=False)
    calls = []
    monkeypatch.setattr(web_server.app.state, "pause_background", lambda: calls.append("pause"), raising=False)
    monkeypatch.setattr(web_server.app.state, "resume_background", lambda: calls.append("resume") or True, raising=False)
    client = TestClient(web_server.app)
    headers = {"X-Hermes-Session-Token": "hold-token"}

    def post(action, **extra):
        return client.post("/api/health/retirement", json={"action": action, **extra}, headers=headers)

    assert client.post("/api/health/retirement", json={"action": "hold"}).status_code == 401

    with fence.work() as admitted:  # an active chat
        assert admitted
        assert post("hold").json() == {"ok": True, "held": True}
        assert fence.active_count() == 1
        with fence.work() as also_admitted:  # admission is NOT closed by a hold
            assert also_admitted
    assert post("resume").json() == {"ok": True, "held": False}
    assert calls == ["pause", "resume"]
    assert post("hold").json() == {"ok": True, "held": True}
    # A rollback after hold still gets a normal prepare/cancel permit.
    permit = post("prepare").json()
    assert permit["ok"] is True
    assert post("cancel", token=permit["token"]).json() == {"ok": True}

    # Once committed (or SIGUSR1 begin_drain), neither action reopens anything.
    fence.begin_drain()
    calls.clear()
    assert post("resume").json() == {"ok": False, "held": False, "reason": "retired"}
    assert post("hold").json() == {"ok": False, "held": False, "reason": "retired"}
    assert calls == []
    with fence.work() as admitted:
        assert not admitted


def test_hold_route_refuses_when_listener_has_no_producers(monkeypatch):
    from hermes_cli import web_server

    monkeypatch.setattr(backend_retirement, "retirement", backend_retirement.RetirementFence())
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "hold-token")
    monkeypatch.setattr(web_server.app.state, "gateway_runner", None, raising=False)
    for name in ("pause_background", "resume_background"):
        monkeypatch.setattr(web_server.app.state, name, None, raising=False)
    client = TestClient(web_server.app)
    reply = client.post("/api/health/retirement", json={"action": "hold"}, headers={"X-Hermes-Session-Token": "hold-token"})
    assert reply.json() == {"ok": False, "held": False, "reason": "unsupported"}
