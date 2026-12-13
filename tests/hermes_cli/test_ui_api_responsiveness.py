"""The split listener keeps admission disk/config work off its event loop."""
import asyncio
import threading

import httpx
import pytest
from fastapi import APIRouter, Depends

from hermes_cli.ui_api.server import create_app


@pytest.mark.parametrize("stage", ["discovery", "consent", "secrets", "secondary"])
def test_concurrent_plugin_admission_does_not_block_health(monkeypatch, stage):
    from hermes_cli import web_server_dashboard as dashboard
    from hermes_cli import web_server_plugin_profiles as plugins
    from hermes_cli import web_server_profiles as profiles

    started, release = threading.Event(), threading.Event()
    owner = threading.get_ident()

    def blocked(*args):
        started.set()
        assert release.wait(5), "health request did not release admission"
        assert threading.get_ident() != owner
        return [] if stage == "discovery" else True if stage == "consent" else None

    app = create_app(session_token="fixture-token")
    if stage == "discovery":
        from hermes_cli.ui_api import runtime
        monkeypatch.setattr(runtime, "dashboard_plugins", blocked)
    elif stage == "consent":
        monkeypatch.setattr(dashboard, "_plugin_consent_withheld", blocked)
    else:
        monkeypatch.setattr(dashboard, "_plugin_consent_withheld", lambda plugin: False)
        if stage == "secrets":
            original = profiles._prepare_config_profile_scope

            def prepare(profile):
                blocked()
                return original(profile)

            monkeypatch.setattr(profiles, "_prepare_config_profile_scope", prepare)
        else:
            monkeypatch.setattr(plugins, "_secondary_hosted_plugin", blocked)
        router = APIRouter(dependencies=[Depends(dashboard._plugin_route_secret_scope)])

        @router.post("/api/plugins/fixture/changes")
        def changes():
            return {"ok": True}

        app.include_router(router)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            requests = [asyncio.create_task(client.post(
                "/api/plugins/fixture/changes", headers={"X-Hermes-Session-Token": "fixture-token"}))
                for _ in range(4)]
            try:
                assert await asyncio.to_thread(started.wait, 5)
                response = await asyncio.wait_for(client.get("/healthz"), 2)
                assert response.status_code == 200
                assert not any(task.done() for task in requests)
            finally:
                release.set()
                results = await asyncio.gather(*requests)
            assert [result.status_code for result in results] == [404 if stage in {"consent", "discovery"} else 200] * 4

    asyncio.run(exercise())
