"""Plugin HTTP runtime gate must not queue behind the shared asyncio.to_thread pool."""
from __future__ import annotations

import asyncio
import concurrent.futures
from pathlib import Path
import threading
import time

import httpx

from hermes_cli.config import atomic_config_write
from hermes_cli.ui_api.server import create_app

TOKEN = "gate-isolation-test-token"


def test_ui_api_plugin_gate_isolated_from_wedged_default_executor(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    atomic_config_write(home / "config.yaml", {"plugins": {"enabled": ["fast-fixture"]}})

    plugin_dir = home / "plugins" / "fast-fixture" / "dashboard"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "manifest.json").write_text('{"name":"fast-fixture","api":"plugin_api.py"}')
    (plugin_dir / "plugin_api.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/fast')\n"
        "async def fast():\n"
        "    return {'ok': True}\n"
    )

    app = create_app(host="127.0.0.1", session_token=TOKEN)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": TOKEN}

    async def exercise():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            # Warm initial lazy route installation before wedging the default executor.
            warm = await client.get("/api/plugins/fast-fixture/fast", headers=headers)
            assert warm.status_code == 200 and warm.json() == {"ok": True}

            release = threading.Event()
            wedged = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="wedged-default")
            started = threading.Event()

            def block_forever():
                started.set()
                release.wait(10.0)

            wedged.submit(block_forever)
            assert started.wait(2.0)

            loop = asyncio.get_running_loop()
            loop.set_default_executor(wedged)
            try:
                t0 = time.monotonic()
                resp = await asyncio.wait_for(
                    client.get("/api/plugins/fast-fixture/fast", headers=headers),
                    timeout=1.0,
                )
                elapsed = time.monotonic() - t0
                assert resp.status_code == 200 and resp.json() == {"ok": True}
                assert elapsed < 0.25, f"plugin gate stalled behind default executor ({elapsed:.3f}s)"
            finally:
                release.set()
                await loop.shutdown_default_executor()

    asyncio.run(exercise())
