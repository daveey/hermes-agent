"""Each built-in async ingress waits for a real bridge publication without blocking health.

The transaction and ASGI app are real. Only external work (update HTTP, voice HTTP,
WhatsApp pairing/restart) is replaced. No scope preparation or bridge read is stubbed.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import threading
import time

from fastapi import HTTPException
import httpx
import pytest

from agent.secret_scope import current_secret_scope
from hermes_cli import web_server_profiles
from hermes_cli.web_routers import actions, audio, files, messaging, status
from hermes_constants import get_hermes_home
from tests.hermes_cli import test_plugin_scope_ingress_off_loop as ingress

# Alias fixtures rather than importing names shadowed by test parameters.
daemon = ingress.daemon
probe = ingress.probe
_bundled_root = ingress._bundled_root

ROUTES = [
    ("logs", "GET", "/api/logs?file=agent", None),
    ("cron", "GET", "/api/cron/delivery-targets", None),
    ("status", "GET", "/api/status?profile=default", None),
    ("update", "GET", "/api/hermes/update/check", None),
    ("write", "POST", "/api/fs/write-text", {"content": "saved"}),
    ("voices", "GET", "/api/audio/elevenlabs/voices", None),
    ("whatsapp-start", "POST", "/api/messaging/whatsapp/onboarding/start", {}),
    ("whatsapp-apply", "POST", "/api/messaging/whatsapp/onboarding/fixture/apply", {}),
]


def _prepare_route(name, probe, monkeypatch, payload):
    """Keep routes on their real local path, but never call external services."""
    if name == "status":
        # Stop after scope acquisition: host/process probes are not what this test measures.
        def local_reads():
            raise HTTPException(status_code=418, detail="scoped status probe reached")
        monkeypatch.setattr(status, "_status_local_reads", local_reads)
    elif name == "update":
        from hermes_cli import source_check
        monkeypatch.setattr(actions, "is_commit_build", lambda *_: False)
        monkeypatch.setattr(actions, "_dashboard_local_update_managed_externally", lambda: False)
        monkeypatch.setattr(actions, "detect_install_method", lambda *_: "git")
        monkeypatch.setattr(source_check, "check_for_updates", lambda **_: {"behind": 0})
    elif name == "voices":
        # No key => no network request. The real scope is still prepared and installed.
        monkeypatch.setattr(audio, "load_env", dict)
        monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    elif name == "write":
        target = probe.launch / "editable.txt"
        target.write_text("original")
        payload = {**payload, "path": str(target)}
        monkeypatch.setattr(files, "_remote_fs_backend", lambda *_: None)
    elif name.startswith("whatsapp"):
        session = probe.launch / "platforms" / "whatsapp" / "session"
        session.mkdir(parents=True)
        (session / "creds.json").write_text("{}")
        # Already-linked path: no pairing process or timer. Preserve the real onboarding locks.
        monkeypatch.setattr(messaging, "_whatsapp_session_path", lambda: session)
        monkeypatch.setattr(messaging, "_whatsapp_onboarding_sessions", {})
        if name == "whatsapp-apply":
            record = messaging._WhatsAppOnboardingSession(
                proc=None, mode="bot", allowed_users="", session_path=str(session),
                expires_at="fixture", expires_at_ts=time.time() + 3600, status="connected")
            messaging._whatsapp_onboarding_sessions["fixture"] = record
            monkeypatch.setattr(messaging, "save_env_value", lambda *_: None)
            monkeypatch.setattr(messaging, "_write_platform_enabled", lambda *_: None)
            monkeypatch.setattr(messaging, "_restart_gateway_after_whatsapp_onboarding",
                                lambda *_: {"restart_started": False})
    return payload


@pytest.mark.parametrize("name,method,path,payload", ROUTES, ids=[row[0] for row in ROUTES])
def test_builtin_ingress_waits_off_loop_for_complete_bridge(probe, monkeypatch, name, method, path, payload):
    payload = _prepare_route(name, probe, monkeypatch, payload)
    installed, reset = [], []
    real_install = web_server_profiles._install_config_profile_scope

    owner_thread = threading.get_ident()

    @contextmanager
    def observe_install(prepared):
        # File validation also enters legitimate nested synchronous scopes on a worker.
        thread = threading.get_ident()
        task = asyncio.current_task() if thread == owner_thread else None
        before_home, before_secrets = get_hermes_home(), current_secret_scope()
        try:
            with real_install(prepared):
                scope = current_secret_scope()
                assert scope is not None
                installed.append((thread, task, str(get_hermes_home()),
                                  {key: scope.get(key) for key in ingress.NAMES}))
                try:
                    yield
                finally:
                    reset.append((thread, asyncio.current_task() if thread == owner_thread else None))
        finally:
            assert get_hermes_home() == before_home
            assert current_secret_scope() is before_secrets

    async def run():
        # Freeze the launch environment before the held refresh, as production does at startup.
        async with web_server_profiles.config_profile_scope_async(None):
            assert current_secret_scope()[ingress.LISTED] == "111"
        monkeypatch.setattr(web_server_profiles, "_install_config_profile_scope", observe_install)
        gaps = []
        stop = asyncio.Event()
        transport = httpx.ASGITransport(app=probe.asgi)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            ticker = asyncio.create_task(ingress._ticks(stop, gaps))
            try:
                with ingress._Bridge() as load:
                    watchdog = threading.Timer(3.0, load.release.set)
                    watchdog.start()
                    request = asyncio.create_task(client.request(method, path, json=payload, headers=probe.owner))
                    try:
                        await asyncio.sleep(0.4)  # health: allow HX013 -- the held observation window is the behavior under test
                        waiting, early_install = not request.done(), bool(installed)
                        health_start = time.perf_counter()
                        health = await asyncio.wait_for(client.get("/api/health"), 2)
                        report = {"waiting": waiting, "early_install": early_install,
                                  "watchdog": load.release.is_set(), "gap": max(gaps, default=0),
                                  "health": health.status_code, "health_s": time.perf_counter() - health_start}
                    finally:
                        watchdog.cancel()
                response = await asyncio.wait_for(request, 10)
                return report, response
            finally:
                stop.set()
                await ticker

    report, response = asyncio.run(run())
    assert not report["watchdog"], report
    assert report["gap"] < 0.5, report
    assert report["health"] == 200 and report["health_s"] < 0.5, report
    assert report["waiting"] and not report["early_install"], report
    assert response.status_code == (418 if name == "status" else 200), response.text
    assert installed, "route never reached its real profile scope"
    assert sorted((thread, id(task)) for thread, task, _, _ in installed) == sorted(
        (thread, id(task)) for thread, task in reset)
    assert any(thread == owner_thread and task is not None for thread, task, _, _ in installed)
    for thread, task, home, values in installed:
        assert (task is not None) == (thread == owner_thread)
        assert home == str(probe.launch)
        ingress._complete_publication(values)
    if name == "write":
        assert (probe.launch / "editable.txt").read_text() == "saved"
