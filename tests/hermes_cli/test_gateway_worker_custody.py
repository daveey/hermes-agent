"""Real AF_UNIX wire, mocked launchctl: portable custody ordering, never native acceptance."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import plistlib
import socket
import subprocess
import tempfile
import threading
import time

import pytest

from hermes_cli import gateway_launchd_runtime as runtime
from hermes_cli.gateway_custody.client import (
    CUSTODY_ENV, WORKER_MARKERS, WORKER_LABEL_PREFIX, CustodyRefusal,
    preserve_custody_env, worker_custody,
)

pytestmark = pytest.mark.platforms("posix")


@contextmanager
def provider(respond, events):
    # The repository cwd is shorter than pytest's nested home, within sockaddr_un on both OSes.
    with tempfile.TemporaryDirectory(prefix="wc-", dir=Path.cwd()) as directory:
        path = str(Path(directory) / "s")
        stop = threading.Event()
        errors = []
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(path)
            server.listen()
            server.settimeout(0.1)

            def serve():
                try:
                    while not stop.is_set():
                        try:
                            conn, _ = server.accept()
                        except TimeoutError:
                            continue
                        with conn:
                            data = bytearray()
                            while not data.endswith(b"\n"):
                                chunk = conn.recv(4096)
                                if not chunk:
                                    break
                                data.extend(chunk)
                            request = json.loads(data)
                            events.append(request)
                            reply = respond(request)
                            if reply is None:
                                stop.wait(2)
                            else:
                                wire = reply if isinstance(reply, bytes) else json.dumps(reply).encode() + b"\n"
                                try:
                                    conn.sendall(wire)
                                except BrokenPipeError:
                                    pass  # timeout/oversize controls close before this fixture writes
                except (OSError, ValueError) as exc:
                    errors.append(exc)

            thread = threading.Thread(target=serve)
            thread.start()
            try:
                yield {CUSTODY_ENV[0]: path, CUSTODY_ENV[1]: "test-run", CUSTODY_ENV[2]: "test-capability"}
            finally:
                stop.set()
                thread.join(5)
                assert not thread.is_alive()
                assert not errors


def positive(request):
    return dict(version=1, ok=True, enrollment=request.get("enrollment", "a" * 32),
                sequence=request.get("sequence", 1), target=request["target"], nonce=request["nonce"])


@pytest.fixture
def launch_calls(monkeypatch):
    events = []

    def launchctl(*args, timeout):
        events.append(args)
        if args[0] == "bootstrap":
            with open(args[2], "rb") as handle:
                events.append(plistlib.load(handle))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(runtime, "_launchctl", launchctl)
    return events


def launch(tmp_path, env, **kwargs):
    return runtime.start_gateway_job(["python", "-c", "pass"], env=env, cwd=tmp_path,
                                     log_path=tmp_path / "stdio.log", **kwargs)


def test_enrollment_before_bootstrap_disable_then_bind_and_replacement(tmp_path, launch_calls):
    with provider(positive, launch_calls) as env:
        first = launch(tmp_path, env)
        second = launch(tmp_path, env)
    assert first.target != second.target
    for offset, job in ((0, first), (5, second)):
        enroll, bootstrap, plist, disable, bind = launch_calls[offset:offset + 5]
        assert enroll["op"] == "enroll"
        assert enroll["version"] == 1
        assert enroll["run_id"] == env[CUSTODY_ENV[1]]
        assert enroll["token"] == env[CUSTODY_ENV[2]]
        assert enroll["target"] == job.target
        label = job.target.split("/")[-1]
        assert label.startswith(WORKER_LABEL_PREFIX)
        assert len(label.removeprefix(WORKER_LABEL_PREFIX)) == 32
        assert len(enroll["nonce"]) == 32
        assert bootstrap[0] == "bootstrap"
        assert plist["Label"] == label
        assert plist["EnvironmentVariables"] == env
        assert plist["RunAtLoad"] is True
        assert "KeepAlive" not in plist
        assert disable == ("disable", job.target)
        assert bind == {**enroll, "op": "bind", "enrollment": "a" * 32, "sequence": 1}
    assert len(launch_calls) == 10  # no list/remove/bootout, even on replacement
    assert not list(tmp_path.glob(".*.plist"))


_BAD_REPLIES = [
    {"ok": False, "error": "fsync refused"}, {"version": True}, {"version": 2},
    {"ok": 1}, {"target": "gui/0/foreign"}, {"nonce": "b" * 32},
    {"sequence": 0}, {"sequence": -1}, {"sequence": True}, {"sequence": "1"},
    {"sequence": 1.0}, {"enrollment": "A" * 32}, {"enrollment": "abc"},
    b"not json\n", b"[]\n", b"{}\n{}\n", b"{}", b"x" * 65537,
    b'{"version":1,"version":1}\n', b"\xff\n",
]


@pytest.mark.parametrize("bad", _BAD_REPLIES)
def test_enroll_failure_has_zero_launchctl_or_cleanup(tmp_path, launch_calls, bad):
    def respond(request):
        return {**positive(request), **bad} if isinstance(bad, dict) else bad

    with provider(respond, launch_calls) as env:
        with pytest.raises(CustodyRefusal):
            launch(tmp_path, env)
    assert len(launch_calls) == 1 and launch_calls[0]["op"] == "enroll"
    assert not list(tmp_path.glob(".*.plist"))


@pytest.mark.parametrize("bad", [{"enrollment": "b" * 32}, {"sequence": 2}, *_BAD_REPLIES])
def test_bind_failure_is_distinct_and_never_cleans_up(tmp_path, launch_calls, bad):
    def respond(request):
        if request["op"] == "enroll":
            return positive(request)
        return {**positive(request), **bad} if isinstance(bad, dict) else bad

    with provider(respond, launch_calls) as env:
        with pytest.raises(CustodyRefusal):
            launch(tmp_path, env)
    assert [event[0] for event in launch_calls if isinstance(event, tuple)] == ["bootstrap", "disable"]
    assert launch_calls[-1]["op"] == "bind"


@pytest.mark.parametrize("operation", ["enroll", "bind"])
def test_socket_timeout_is_unknown_without_retry(tmp_path, launch_calls, operation):
    def respond(request):
        return None if request["op"] == operation else positive(request)

    with provider(respond, launch_calls) as env:
        with pytest.raises(CustodyRefusal):
            launch(tmp_path, env, deadline=time.monotonic() + 0.3)
    assert sum(isinstance(event, dict) and event.get("op") == operation for event in launch_calls) == 1
    assert [event[0] for event in launch_calls if isinstance(event, tuple)] == (
        [] if operation == "enroll" else ["bootstrap", "disable"])


def test_unreachable_provider_never_launches(tmp_path, launch_calls):
    with pytest.raises(CustodyRefusal):
        launch(tmp_path, dict(zip(CUSTODY_ENV, ("/no-such-custody-socket", "run", "token"))))
    assert launch_calls == []


@pytest.mark.parametrize("missing", CUSTODY_ENV)
def test_partial_env_cannot_downgrade_to_legacy(tmp_path, launch_calls, missing):
    env = dict(zip(CUSTODY_ENV, ("/socket", "run", "token")))
    env.pop(missing)
    with pytest.raises(CustodyRefusal):
        launch(tmp_path, env)
    assert launch_calls == []


@pytest.mark.parametrize("key", CUSTODY_ENV)
@pytest.mark.parametrize("value", ["", "worker"])
def test_any_contract_or_worker_marker_without_full_contract_refuses(tmp_path, launch_calls, key, value):
    with pytest.raises(CustodyRefusal):
        launch(tmp_path, {key: value})
    assert launch_calls == []


@pytest.mark.parametrize("key", WORKER_MARKERS)
def test_worker_markers_without_custody_env_returns_none(key):
    assert worker_custody({key: "run"}) is None


@pytest.mark.parametrize("path", ["relative/socket", "", "/bad\0socket"])
def test_invalid_socket_path_refuses(tmp_path, launch_calls, path):
    with pytest.raises(CustodyRefusal):
        launch(tmp_path, dict(zip(CUSTODY_ENV, (path, "run", "token"))))
    assert launch_calls == []


@pytest.mark.parametrize("failure", ["bootstrap", "disable"])
@pytest.mark.parametrize("result", [None, 1])
def test_uncertain_submission_or_disable_is_sticky_no_retry(tmp_path, monkeypatch, failure, result):
    events = []

    def launchctl(*args, timeout):
        events.append(args)
        return (None if result is None else subprocess.CompletedProcess(args, result, "", "")) if args[0] == failure else subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(runtime, "_launchctl", launchctl)
    with provider(positive, events) as env:
        with pytest.raises(CustodyRefusal):
            launch(tmp_path, env)
    assert [item[0] for item in events if isinstance(item, tuple)] == (
        ["bootstrap"] if failure == "bootstrap" else ["bootstrap", "disable"])
    assert sum(isinstance(item, dict) for item in events) == 1  # enroll only, never bind/cancel


def test_ordinary_launch_and_cleanup_exclude_protected_worker_labels(tmp_path, monkeypatch):
    events = []
    protected = WORKER_LABEL_PREFIX + "a" * 32
    legacy = runtime.LABEL_PREFIX + "old"

    def launchctl(*args, timeout):
        events.append(args)
        return subprocess.CompletedProcess(args, 0, f"- 0 {protected}\n- 0 {legacy}\n- 0 ai.hermes.gateway\n", "")

    monkeypatch.setattr(runtime, "_launchctl", launchctl)
    job = launch(tmp_path, {})
    assert job.target.split("/")[-1].startswith(runtime.LABEL_PREFIX)
    assert [args[0] for args in events] == ["list", "remove", "bootstrap"]
    assert events[1] == ("remove", legacy)
    assert all(protected not in args and "ai.hermes.gateway" not in args for args in events)


def test_ordinary_bootstrap_refusal_retains_legacy_none(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_launchctl", lambda *args, **kwargs: None)
    assert launch(tmp_path, {}) is None
    assert worker_custody({}) is None


@pytest.mark.parametrize("keys", [CUSTODY_ENV, (CUSTODY_ENV[0],), WORKER_MARKERS, ()])
def test_scrubbing_preserves_original_contract_including_partial_empty(keys):
    source = {key: "" if key == CUSTODY_ENV[0] else "original" for key in keys}
    target = {**dict.fromkeys((*CUSTODY_ENV, *WORKER_MARKERS), "foreign"), "HERMES_HOME": "profile"}
    preserve_custody_env(source, target)
    assert target == {**source, "HERMES_HOME": "profile"}


@pytest.mark.parametrize("host", [True, False])
def test_restart_watcher_profile_rebuild_preserves_contract(monkeypatch, host):
    from hermes_cli import gateway_restart_env as restart
    for key in (*CUSTODY_ENV, *WORKER_MARKERS):
        monkeypatch.delenv(key, raising=False)
    source = dict(zip(CUSTODY_ENV, ("/original", "run", "token")))
    for key, value in source.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(restart, "_host_gateway_watcher_env", lambda: {"HERMES_HOME": "target"})
    monkeypatch.setattr(restart, "profile_gateway_restart_env", lambda home: {"HERMES_HOME": "target"})
    env = restart.restart_watcher_env(["gateway"], host=host, home="target")
    assert all(env[key] == value for key, value in source.items())
    assert env["HERMES_HOME"] == "target"
