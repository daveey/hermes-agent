"""Pre-flip smoke uses the real app and, when installed, real hermes-mods code."""
import io
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.deploy_smoke import __main__ as entry
from scripts.deploy_smoke.worker import OfflineFence, check_routes


def test_missing_mods_fails_closed_but_checks_real_http(tmp_path):
    result = entry.run(tmp_path / "missing-mods")
    assert result["ok"] is False
    assert "real hermes-mods session-panel plugin missing" in result["plugin"]["error"]
    assert all(row["ok"] for row in result["routes"])
    assert {row["status"] for row in result["routes"]} == {200, 401}
    assert result["offline_violations"] == []
    assert result["elapsed_seconds"] < 10


def test_installed_real_mods_load_and_serve_offline(monkeypatch, tmp_path):
    mods = Path.home() / "code" / "hermes-mods"
    if not (mods / "plugins/session-panel/plugin.yaml").exists():
        pytest.skip("real hermes-mods checkout is not installed; smoke itself fails closed")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-child")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://203.0.113.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://203.0.113.1:1")
    original = entry.subprocess.run

    def launch(*args, **kwargs):
        env = kwargs["env"]
        assert "OPENAI_API_KEY" not in env
        assert "HERMES_AURORA_CP_URL" not in env
        assert "HTTPS_PROXY" not in env
        assert env["HERMES_HOME"] != str(tmp_path)
        assert env["HERMES_DISABLE_LAZY_INSTALLS"] == "1"
        return original(*args, **kwargs)

    monkeypatch.setattr(entry.subprocess, "run", launch)
    result = entry.run(mods)
    assert result["ok"], result
    assert result["plugin"]["ok"]
    assert result["plugin"]["source"] == str(mods / "plugins/session-panel")
    assert any(row["path"] == "/api/plugins/session-panel/status" and row["ok"]
               for row in result["routes"])
    assert result["offline_violations"] == []
    assert result["elapsed_seconds"] < 10


def test_deadline_is_a_failure(monkeypatch, tmp_path):
    def hung(command, **kwargs):
        assert kwargs["timeout"] == 9
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(entry.subprocess, "run", hung)
    assert entry.run(tmp_path) == {"ok": False, "error": "offline smoke exceeded 9s deadline"}


def test_cli_reports_failure_exit_and_json(monkeypatch, capsys):
    monkeypatch.setattr(entry, "run", lambda path: {"ok": False, "error": str(path)})
    assert entry.main(["--mods-dir", "/missing/mods"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "/missing/mods"


@pytest.mark.parametrize("address", [("203.0.113.1", 443), ("127.0.0.1", 8780), "/live/gateway.sock"])
def test_network_fence_rejects_other_services(address):
    fence = OfflineFence()
    fence.port = 12345
    with pytest.raises(OSError, match="offline smoke refused socket.connect"):
        fence("socket.connect", (None, address))
    assert fence.violations
    fence("socket.connect", (None, ("127.0.0.1", 12345)))


def test_real_audit_hook_stops_dns_and_child_processes():
    code = """
import socket, subprocess, sys
from scripts.deploy_smoke.worker import OfflineFence
fence = OfflineFence()
sys.addaudithook(fence)
for operation in (lambda: socket.getaddrinfo('not-a-real-smoke-host.invalid', 443),
                  lambda: subprocess.run([sys.executable, '-c', 'raise SystemExit(0)'])):
    try:
        operation()
    except OSError:
        continue
    raise AssertionError('offline operation escaped')
assert len(fence.violations) == 2
"""
    proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=3, check=False)
    assert proc.returncode == 0, proc.stderr


def test_route_payload_regression_fails_closed(monkeypatch):
    class BrokenResponse(io.BytesIO):
        status = 200

    class BrokenResponses:
        def open(self, request, timeout):
            return BrokenResponse(b'{"ok": false}')

    monkeypatch.setattr("urllib.request.build_opener", lambda *args: BrokenResponses())
    results = check_routes("http://127.0.0.1:1", "fixture-token", plugin_loaded=True)
    assert all(not result["ok"] for result in results)
