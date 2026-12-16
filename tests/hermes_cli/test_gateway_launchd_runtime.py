"""An unmanaged macOS gateway runs below a resident launchd identity, not its caller.

Local Network Privacy attributes a process to its responsible app; a gateway left running after the
app that started it quits becomes responsible for itself and macOS refuses its LAN connects (a model
server on another machine answers ``No route to host``). A launchd-spawned osascript stays the
responsible code for the job's whole life (#71206).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from hermes_cli import gateway_launchd_runtime as launchd_runtime
from hermes_cli.gateway_launchd_runtime import GatewayJob, start_gateway_job
from tests.waiting import wait_until


def _command_of(pid: int) -> str:
    return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, encoding="utf-8",
                          check=False, stdin=subprocess.DEVNULL).stdout.strip()


@pytest.mark.platforms("macos")
def test_gateway_job_is_a_launchd_child_that_reads_as_unsupervised(tmp_path):
    report = tmp_path / "report.json"
    release = tmp_path / "release"
    child = (
        "import json, os, pathlib, time; "
        f"pathlib.Path({str(report)!r}).write_text(json.dumps({{'ppid': os.getppid(), "
        "'xpc': os.environ.get('XPC_SERVICE_NAME'), 'marker': os.environ.get('PROBE_MARKER')})); "
        f"[time.sleep(0.1) for _ in range(300) if not pathlib.Path({str(release)!r}).exists()]"
    )
    helper = launchd_runtime._signed_parent(None)
    job = start_gateway_job([sys.executable, "-c", child], env={**os.environ, "PROBE_MARKER": "env-carried"},
                            cwd=tmp_path, log_path=tmp_path / "gateway-stdio.log")
    assert job is not None, "launchd refused the job in this user's GUI domain"
    try:
        try:
            wait_until(lambda: report.exists() or job.poll() is not None, timeout=30)
        except AssertionError:
            pass  # the assert below names what the job did instead
        log = tmp_path / "gateway-stdio.log"
        state = subprocess.run(["launchctl", "print", job.target], capture_output=True, text=True, encoding="utf-8",
                               check=False, stdin=subprocess.DEVNULL).stdout
        assert report.exists(), (f"tmp={tmp_path}\nlog={log.read_text(encoding='utf-8') if log.exists() else None!r}\n"
                                 f"launchctl print:\n{state[:3000]}")
        seen = json.loads(report.read_text(encoding="utf-8-sig"))
        wrapper = seen["ppid"]
        # The caller is not an ancestor: launchd spawned the resident identity parent.
        expected = str(helper) if helper is not None else "/usr/bin/osascript"
        assert _command_of(wrapper).startswith(expected), _command_of(wrapper)
        assert subprocess.run(["ps", "-o", "ppid=", "-p", str(wrapper)], capture_output=True, text=True, encoding="utf-8",
                              check=False, stdin=subprocess.DEVNULL).stdout.strip() == "1"
        assert seen["marker"] == "env-carried"
        # Read as unsupervised, or /restart would exit for a respawn no KeepAlive provides.
        assert seen["xpc"] == "0"
        assert not list(tmp_path.glob(".*.plist")), "the plist holding the launch env must not stay on disk"
        assert job.poll() is None
    finally:
        release.write_text("", encoding="utf-8")
    assert wait_until(lambda: job.poll() is not None, timeout=30)
    assert job.poll() == 0


def test_signed_helper_keeps_private_command_env_and_logs(tmp_path, monkeypatch):
    import plistlib
    helper = tmp_path / "Signed Python.app" / "python3"
    monkeypatch.setattr(launchd_runtime, "_signed_parent", lambda deadline: helper)
    monkeypatch.setattr(launchd_runtime, "worker_custody", lambda env: None)
    payloads = []

    def launchctl(*args, timeout):
        if args[0] == "bootstrap":
            with open(args[2], "rb") as handle:
                payloads.append(plistlib.load(handle))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(launchd_runtime, "_launchctl", launchctl)
    command = ["/private worker/python", "-m", "hermes_cli.main", "gateway", "run", "--idle-exit"]
    log = tmp_path / "stdio.log"
    job = start_gateway_job(command, env={"PRIVATE_ENV": "kept"}, cwd=tmp_path, log_path=log)
    assert job is not None
    payload = payloads[0]
    assert payload["ProgramArguments"] == [str(helper), "-I", "-c", launchd_runtime._SIGNED_PARENT,
                                            "/usr/bin/env", "XPC_SERVICE_NAME=0", *command]
    assert payload["EnvironmentVariables"] == {"PRIVATE_ENV": "kept"}
    assert payload["StandardOutPath"] == payload["StandardErrorPath"] == str(log)
    assert "KeepAlive" not in payload
    assert not list(tmp_path.glob(".*.plist"))


@pytest.mark.parametrize("failure", ["timeout", "os_error", "invalid"])
def test_installed_helper_verification_failure_never_bootstraps_osascript(tmp_path, monkeypatch, failure):
    from pathlib import Path
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    helper = tmp_path / "Applications/Hermes Python.app/Contents/MacOS/python3"
    helper.parent.mkdir(parents=True)
    helper.touch(mode=0o700)
    monkeypatch.setattr(launchd_runtime, "worker_custody", lambda env: None)
    monkeypatch.setattr(launchd_runtime, "_remove_finished_jobs", lambda deadline: None)

    def verify(argv, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if failure == "os_error":
            raise OSError("verification unavailable")
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(launchd_runtime.subprocess, "run", verify)
    monkeypatch.setattr(launchd_runtime, "_launchctl", lambda *a, **k: pytest.fail("must not submit a fallback"))
    with pytest.raises(launchd_runtime.SignedParentUnavailable):
        start_gateway_job(["private-python", "-m", "hermes_cli.main"], env={}, cwd=tmp_path,
                          log_path=tmp_path / "stdio.log")
    assert not list(tmp_path.glob(".*.plist"))


def test_only_sealed_trusted_installed_helper_is_selected(tmp_path, monkeypatch):
    returncode = 0
    from pathlib import Path
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    helper = tmp_path / "Applications/Hermes Python.app/Contents/MacOS/python3"
    helper.parent.mkdir(parents=True)
    helper.write_text("fixture")
    helper.chmod(0o700)
    calls = []
    timeouts = []

    def run(argv, **kwargs):
        calls.append(argv)
        timeouts.append(kwargs.get("timeout"))
        return subprocess.CompletedProcess(argv, returncode)

    monkeypatch.setattr(launchd_runtime.subprocess, "run", run)
    assert launchd_runtime._signed_parent(None) == (helper if returncode == 0 else None)
    assert calls[0][:4] == ["/usr/bin/codesign", "--verify", "--strict",
                            '-R=anchor apple generic and identifier "com.daveey.hermes-python"']
    assert timeouts[0] >= 15
    calls.clear()
    with pytest.raises(TimeoutError):
        launchd_runtime._signed_parent(0)
    assert calls == []
    helper.chmod(0o600)
    with pytest.raises(launchd_runtime.SignedParentUnavailable):
        launchd_runtime._signed_parent(None)
    helper.unlink()
    with pytest.raises(launchd_runtime.SignedParentUnavailable):
        launchd_runtime._signed_parent(None)
    (tmp_path / "Applications/Hermes Python.app").rename(tmp_path / "absent-helper")
    calls.clear()
    assert launchd_runtime._signed_parent(None) is None
    assert calls == []


@pytest.mark.parametrize("deadline, expected_timeout", [(None, 30), (140, 30), (118, 18), (0, 0)])
def test_signed_helper_background_verification_uses_remaining_startup_budget(
    tmp_path, monkeypatch, deadline, expected_timeout,
):
    from pathlib import Path
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    helper = tmp_path / "Applications/Hermes Python.app/Contents/MacOS/python3"
    helper.parent.mkdir(parents=True)
    helper.touch(mode=0o700)
    monkeypatch.setattr(launchd_runtime.time, "monotonic", lambda: 100)
    calls = []

    def verify(argv, **kwargs):
        calls.append(kwargs["timeout"])
        # Background QoS can take longer than the former 15-second cap.
        if kwargs["timeout"] < 18:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(launchd_runtime.subprocess, "run", verify)
    if expected_timeout == 0:
        with pytest.raises(TimeoutError, match="signed helper verification deadline"):
            launchd_runtime._signed_parent(deadline)
        assert calls == []
    else:
        assert launchd_runtime._signed_parent(deadline) == helper
        assert calls == [expected_timeout]


def test_signed_parent_preserves_exit_and_signal_forwarding(tmp_path):
    import signal
    ready = tmp_path / "ready"
    code = ("import pathlib,signal,sys,time; "
            "signal.signal(signal.SIGTERM,lambda n,f:sys.exit(23)); "
            f"pathlib.Path({str(ready)!r}).touch(); time.sleep(30)")
    parent = subprocess.Popen([sys.executable, "-I", "-c", launchd_runtime._SIGNED_PARENT,
                               sys.executable, "-c", code])
    try:
        wait_until(ready.exists, timeout=10)
        parent.send_signal(signal.SIGTERM)
        assert parent.wait(timeout=10) == 23
    finally:
        if parent.poll() is None:
            parent.terminate()
            parent.wait(timeout=10)
    assert subprocess.run([sys.executable, "-I", "-c", launchd_runtime._SIGNED_PARENT,
                           sys.executable, "-c", "raise SystemExit(7)"], check=False).returncode == 7
    assert subprocess.run([sys.executable, "-I", "-c", launchd_runtime._SIGNED_PARENT,
                           sys.executable, "-c", "import os,signal; os.kill(os.getpid(),signal.SIGTERM)"],
                          check=False).returncode == 128 + signal.SIGTERM


def test_a_job_keeps_reporting_its_exit_past_the_spawn_deadline_once_the_ensure_moves_it(monkeypatch):
    """A slow start the ensure keeps waiting on must still surface the job's exit (runtime_exited)."""
    import time
    calls = []

    def launchctl(*args, timeout):
        calls.append(timeout)
        return None if timeout <= 0 else subprocess.CompletedProcess(args, 0, "\tlast exit code = 1\n", "")
    monkeypatch.setattr(launchd_runtime, "_launchctl", launchctl)
    job = GatewayJob("gui/501/probe", deadline=time.monotonic() - 1)
    assert job.poll() is None
    job.extend_deadline(time.monotonic() + 60)
    job._checked = 0.0
    assert job.poll() == 1
