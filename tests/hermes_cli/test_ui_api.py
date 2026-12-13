"""Stateless listener HTTP parity and real process startup/shutdown contracts."""
import importlib.abc
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request

import pytest
from tests._fixtures import local_stores

local_projects = local_stores.local_projects
from fastapi.testclient import TestClient

from hermes_cli.ui_api.server import create_app


TOKEN = "ui-api-test-credential"
HEADERS = {"X-Hermes-Session-Token": TOKEN}


@pytest.fixture
def client(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_AURORA_CP_URL", raising=False)
    with TestClient(create_app(session_token=TOKEN), base_url="http://127.0.0.1") as client:
        yield client


def test_gzip_negotiation_and_small_response(client):
    payload = {"rows": ["lane-deck-entry" * 100] * 1000}

    # Install before the lazy catch-all: exercise the real listener middleware
    # without importing backend storage or plugin implementations.
    async def large_response():
        return payload

    app = client.app
    app.add_api_route("/api/profiles/compression-fixture", large_response)
    app.router.routes.insert(0, app.router.routes.pop())
    url = "/api/profiles/compression-fixture"
    identity = client.get(url, headers={**HEADERS, "Accept-Encoding": "identity"})
    compressed = client.get(url, headers={**HEADERS, "Accept-Encoding": "gzip, deflate"})
    assert identity.status_code == compressed.status_code == 200
    assert "content-encoding" not in identity.headers
    assert compressed.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in compressed.headers["vary"]
    assert int(compressed.headers["content-length"]) < len(identity.content) / 5
    assert compressed.json() == identity.json() == payload
    health = client.get("/healthz", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in health.headers


def test_private_boundary_and_surface(client):
    assert client.get("/healthz").json() == {"ok": True, "service": "hermes-ui-api"}
    assert client.get("/api/profiles").status_code == 401
    assert client.get("/api/plugins/not-installed/test").status_code == 401
    assert client.get("/api/profiles?token=" + TOKEN).status_code == 401
    assert client.get("/api/profiles", headers={**HEADERS, "Host": "untrusted.example"}).status_code == 400
    assert client.get("/api/profiles", headers={**HEADERS, "X-Hermes-Gateway-Ticket": "foreign"}).status_code == 401
    assert client.get("/api/ws", headers=HEADERS).status_code == 404
    assert client.get("/api/pty", headers=HEADERS).status_code == 404
    assert client.get("/docs", headers=HEADERS).status_code == 404
    with pytest.raises(ValueError, match="loopback"):
        create_app(host="0.0.0.0", session_token=TOKEN)
    with pytest.raises(ValueError, match="nonempty"):
        create_app(session_token="")


class NoTurnImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"hermes_cli.web_server", "tui_gateway.server", "run_agent"}:
            pytest.fail(f"stateless route imported turn composition root: {fullname}")


def test_profile_routes_do_not_load_turn_server(client, monkeypatch, local_projects):
    from persistence_assembly import open_persistence, profile_scope
    with open_persistence(profile_scope()) as store:
        store.ready()
    monkeypatch.setattr(sys, "meta_path", [NoTurnImports(), *sys.meta_path])
    response = client.get("/api/profiles", headers=HEADERS)
    assert response.status_code == 200
    assert [p["name"] for p in response.json()["profiles"]] == ["default"]
    assert client.get("/api/profiles/active", headers=HEADERS).status_code == 200
    assert client.get("/api/profiles/sessions", headers=HEADERS).status_code == 200
    tree = client.get("/api/profiles/projects/tree", headers=HEADERS)
    assert tree.status_code == 200
    assert tree.json()["errors"] == []
    assert client.get("/api/profiles", headers=HEADERS).status_code == 200


def test_plugin_hot_mount_consent_and_profile_scope(client, monkeypatch):
    from hermes_cli.config import atomic_config_write
    from hermes_constants import get_hermes_home
    home = get_hermes_home()
    dashboard = home / "plugins" / "ui-fixture" / "dashboard"
    dashboard.mkdir(parents=True)
    (dashboard / "manifest.json").write_text(json.dumps({"name": "ui-fixture", "api": "plugin_api.py"}))
    (dashboard / "plugin_api.py").write_text(
        "from fastapi import APIRouter\nfrom hermes_constants import get_hermes_home\n"
        "router = APIRouter()\n@router.get('/value')\ndef value():\n"
        "    return {'home': str(get_hermes_home())}\n")
    monkeypatch.setattr(sys, "meta_path", [NoTurnImports(), *sys.meta_path])
    assert client.get("/api/plugins/ui-fixture/value", headers=HEADERS).status_code == 404
    atomic_config_write(home / "config.yaml", {"plugins": {"enabled": ["ui-fixture"]}})
    response = client.get("/api/plugins/ui-fixture/value", headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json() == {"home": str(home)}
    assert client.get("/api/plugins/ui-fixture/value", headers=HEADERS).status_code == 200
    atomic_config_write(home / "config.yaml", {"plugins": {"enabled": ["ui-fixture"], "disabled": ["ui-fixture"]}})
    assert client.get("/api/plugins/ui-fixture/value", headers=HEADERS).status_code == 404
    assert client.get("/api/plugins/ui-fixture/missing", headers=HEADERS).status_code == 404


def test_bulk_mount_during_ui_api_request_does_not_shadow_other_plugins(client):
    """A plugin importing web_server (or triggering _mount_plugin_api_routes) inside a ui_api
    request must never append sibling plugin routes behind _plugin_api_hot_mount."""
    from hermes_cli.config import atomic_config_write
    from hermes_constants import get_hermes_home
    home = get_hermes_home()

    for name, body in [
        ("plugin-alpha", (
            "from fastapi import APIRouter\n"
            "from hermes_cli.web_server_dashboard import _mount_plugin_api_routes\n"
            "router = APIRouter()\n"
            "@router.get('/ping')\n"
            "def ping():\n"
            "    _mount_plugin_api_routes()\n"
            "    return {'plugin': 'alpha'}\n"
        )),
        ("plugin-beta", (
            "from fastapi import APIRouter\n"
            "router = APIRouter()\n"
            "@router.get('/status')\n"
            "def status():\n"
            "    return {'plugin': 'beta'}\n"
        )),
    ]:
        dashboard = home / "plugins" / name / "dashboard"
        dashboard.mkdir(parents=True)
        (dashboard / "manifest.json").write_text(json.dumps({"name": name, "api": "plugin_api.py"}))
        (dashboard / "plugin_api.py").write_text(body)

    atomic_config_write(home / "config.yaml", {"plugins": {"enabled": ["plugin-alpha", "plugin-beta"]}})
    assert client.get("/api/plugins/plugin-alpha/ping", headers=HEADERS).json() == {"plugin": "alpha"}
    beta = client.get("/api/plugins/plugin-beta/status", headers=HEADERS)
    assert beta.status_code == 200, beta.text
    assert beta.json() == {"plugin": "beta"}


def test_kanban_uses_aurora_without_local_fallback(client, monkeypatch):
    from hermes_cli import aurora_kanban
    from plugins.kanban.dashboard import aurora_routes
    authority = object()
    monkeypatch.setattr(aurora_kanban, "is_enabled", lambda: True)
    monkeypatch.setattr(aurora_kanban, "AuroraKanbanClient", lambda: authority)

    def detail(task_id, *, client, preview_chars):
        assert client is authority
        assert preview_chars == 0
        return {"task": {"id": task_id}, "source": "aurora"}

    monkeypatch.setattr(aurora_kanban, "get_card_detail", detail)
    monkeypatch.setattr(sys, "meta_path", [NoTurnImports(), *sys.meta_path])
    response = client.get("/api/plugins/kanban/tasks/ui-card", headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["task"]["id"] == "ui-card"
    assert response.json()["source"] == "aurora"

    def unavailable(*args, **kwargs):
        raise TimeoutError("disposable authority unavailable")

    monkeypatch.setattr(aurora_kanban, "get_card_detail", unavailable)
    response = client.get("/api/plugins/kanban/tasks/ui-card", headers=HEADERS)
    assert response.status_code == 503, response.text
    assert aurora_routes.is_enabled()


@pytest.mark.platforms("posix")
def test_cold_start_health_and_sigterm(tmp_path):
    """Explicit product performance acceptance: spawn to HTTP health in under 1s.

    Backend imports and external availability are intentionally not on this cut.
    A queue/readiness receipt replaces an arbitrary startup sleep.
    """
    env = {**os.environ, "HOME": str(tmp_path), "HERMES_HOME": str(tmp_path / ".hermes"),
           "HERMES_DASHBOARD_SESSION_TOKEN": TOKEN, "HERMES_DISABLE_LAZY_INSTALLS": "1"}
    lines = queue.Queue()
    started = time.monotonic()
    proc = subprocess.Popen([sys.executable, "-m", "hermes_cli.ui_api", "--port", "0"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)

    def collect():
        for line in proc.stdout:
            lines.put(line)
    reader = threading.Thread(target=collect, daemon=True)
    reader.start()
    transcript = []
    try:
        deadline = started + 5
        port = None
        while port is None:
            line = lines.get(timeout=max(0.01, deadline - time.monotonic()))
            transcript.append(line)
            match = re.search(r"Uvicorn running on http://127\.0\.0\.1:(\d+)", line)
            if match:
                port = int(match.group(1))
            assert time.monotonic() < deadline, "".join(transcript)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
            assert json.load(response) == {"ok": True, "service": "hermes-ui-api"}
        cold_start = time.monotonic() - started
        assert cold_start < 1, f"cold start: {cold_start:.3f}s"
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/profiles", headers=HEADERS)
        with urllib.request.urlopen(request, timeout=10) as response:
            assert "profiles" in json.load(response)
        stopped = time.monotonic()
        proc.terminate()
        assert proc.wait(timeout=2) == 0
        shutdown = time.monotonic() - stopped
        assert shutdown < 1
        print(f"UI API cold_start={cold_start:.3f}s sigterm={shutdown:.3f}s")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        reader.join(timeout=2)
        proc.stdout.close()
