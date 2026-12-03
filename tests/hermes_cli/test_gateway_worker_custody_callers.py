"""Native dispatch branches with fake launchctl/provider: no gateway or Mac jobs are started."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from hermes_cli.gateway_custody.client import CUSTODY_ENV, WORKER_MARKERS, CustodyRefusal
from tests.hermes_cli import test_gateway_worker_custody as wire

pytestmark = pytest.mark.platforms("macos")


@pytest.fixture
def custody_env(monkeypatch):
    for key in (*CUSTODY_ENV, *WORKER_MARKERS):
        monkeypatch.delenv(key, raising=False)

    def set_env(values):
        for key, value in values.items():
            monkeypatch.setenv(key, value)

    return set_env


def case_env(env, kind, missing, marker):
    return {
        "partial": {key: value for key, value in env.items() if key != missing},
        "marker": {marker: "run"},
        "aurora": {"HERMES_CONTROL_PLANE_RUN_ID": "run"},
    }.get(kind, env)


@pytest.mark.parametrize("kind", ["fsync", "bind", "partial", "marker", "aurora", "no_job"])
def test_initial_start_never_falls_back_after_custody_refusal(tmp_path, monkeypatch, custody_env, kind):
    from hermes_cli import gateway_runtime_start as start
    from hermes_cli import gateway
    from hermes_cli import gateway_launchd_runtime as launchd
    from terminal_backends import local
    events = []

    def respond(request):
        return {"version": 1, "ok": False} if kind == "fsync" or request["op"] == "bind" else wire.positive(request)

    monkeypatch.setattr(gateway, "get_python_path", lambda: sys.executable)
    # Even profile rebuilding that strips every run pin must not lose custody.
    monkeypatch.setattr(local, "gateway_child_env", lambda *args, **kwargs: {})
    monkeypatch.setattr(launchd, "_launchctl", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(start.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("direct-Popen fallback"))
    with wire.provider(respond, events) as env:
        env = case_env(env, kind, CUSTODY_ENV[2], WORKER_MARKERS[0])
        if kind == "no_job":
            monkeypatch.setattr(start, "start_gateway_job", lambda *args, **kwargs: None)
        custody_env(env)
        with pytest.raises(start.RuntimeStartError) as refused:
            start.spawn_unmanaged_gateway(tmp_path, deadline=time.monotonic() + 10)
    assert refused.value.reason == "worker_custody_refused"


@pytest.mark.parametrize("kind", ["fsync", "bind", "partial", "marker", "aurora", "no_job", "no_stdio"])
def test_executed_restart_watcher_never_falls_back(tmp_path, monkeypatch, custody_env, kind):
    from hermes_cli import gateway_restart_watcher as watcher
    from hermes_cli import gateway_launchd_runtime as launchd
    from hermes_cli import _subprocess_compat as compat
    events = []

    def respond(request):
        return {"version": 1, "ok": False} if kind == "fsync" or request["op"] == "bind" else wire.positive(request)

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["watcher", "1", "python", "-c", "pass"])
    monkeypatch.setattr(compat, "pid_exists_stdlib", lambda pid: False)
    monkeypatch.setattr(launchd, "_launchctl", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail("watcher direct-Popen fallback"))
    if kind == "no_job":
        monkeypatch.setattr(launchd, "start_gateway_job", lambda *args, **kwargs: None)
    if kind == "no_stdio":
        # A log failure must not short-circuit the entire custody guard into the legacy branch.
        (tmp_path / "logs").write_text("not a directory", encoding="utf-8")
    with wire.provider(respond, events) as env:
        env = case_env(env, kind, CUSTODY_ENV[1], WORKER_MARKERS[1])
        custody_env(env)
        source = watcher.watcher_source(1, respawn_cwd="", respawn_env_overlay={}, timeout_s=10,
                                        project_root=str(Path(__file__).resolve().parents[2]))
        with pytest.raises(CustodyRefusal):
            exec(compile(source, "<restart-watcher>", "exec"), {"__name__": "__main__"})


def test_initial_ordinary_start_retains_direct_fallback(tmp_path, monkeypatch, custody_env):
    from hermes_cli import gateway_runtime_start as start
    monkeypatch.setattr(start, "start_gateway_job", lambda *args, **kwargs: None)
    sentinel = object()
    monkeypatch.setattr(start.subprocess, "Popen", lambda *args, **kwargs: sentinel)
    assert start.spawn_unmanaged_gateway(tmp_path, deadline=time.monotonic() + 10) is sentinel


def test_custody_client_is_bare_stdlib(tmp_path):
    root = Path(__file__).resolve().parents[2]
    code = (
        f"import sys; sys.path.insert(0, {str(root)!r}); "
        "from hermes_cli.gateway_custody.client import worker_custody; "
        "assert worker_custody({}) is None"
    )
    result = subprocess.run([sys.executable, "-I", "-S", "-c", code], cwd=tmp_path,
                            env=dict(os.environ), capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
