"""Recovery custody, native supervisor exclusion and unchanged fail-closed census."""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

fcntl = pytest.importorskip("fcntl")
SPEC = importlib.util.spec_from_file_location(
    "recovery_under_test", Path(__file__).resolve().parents[2] / "scripts/recover_crash_loop.py")
assert SPEC is not None and SPEC.loader is not None
recovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recovery)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    root = home / ".hermes"
    root.mkdir(parents=True)
    runtime = tmp_path / "run"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(Path, "home", lambda: home)
    dropin = runtime / "systemd/user" / f"{recovery.UNIT}.d" / recovery.DROPIN_NAME
    state = {"LoadState": "loaded", "ActiveState": "activating", "SubState": "auto-restart",
             "MainPID": "0", "ControlPID": "0", "ControlGroup": "", "Restart": "always",
             "NRestarts": "800", "FragmentPath": str(home / ".config/systemd/user" / recovery.UNIT),
             "DropInPaths": "", "Job": "",
             "ExecStart": "{ path=" + str(root / "hermes-agent/.hermes/bin/hermes") +
             " ; argv[]=" + str(root / "hermes-agent/.hermes/bin/hermes") + " gateway run ; }"}
    calls = []

    def systemctl(*args):
        calls.append(args)
        if args == ("daemon-reload",):
            state["Restart"] = "no" if dropin.exists() else "always"
            state["DropInPaths"] = str(dropin) if dropin.exists() else ""
            if dropin.exists():
                state.update(ActiveState="failed", SubState="failed")
        return ""
    monkeypatch.setattr(recovery, "systemctl", systemctl)
    monkeypatch.setattr(recovery, "properties", lambda: dict(state))
    return SimpleNamespace(root=root, dropin=dropin, state=state, calls=calls)


def test_real_process_ownership_refuses_live_runtime_and_preserves_record(tmp_path):
    path = tmp_path / "gateway.lock"
    path.write_text("old-publication")
    with path.open() as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(recovery.RecoveryRefused, match="ownership busy"):
            with recovery.runtime_locks([tmp_path]):
                pytest.fail("live runtime was admitted")
    assert path.read_text() == "old-publication"


def test_locks_exclude_real_contender_and_release(tmp_path):
    code = "import fcntl,sys; f=open(sys.argv[1],'r+'); fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)"
    with recovery.runtime_locks([tmp_path]) as check:
        check()
        result = subprocess.run([sys.executable, "-c", code, str(tmp_path / "gateway.lock")],
                                capture_output=True, text=True, timeout=10, check=False)
        assert result.returncode != 0 and "BlockingIOError" in result.stderr
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path / "gateway.lock")],
                            capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0


def test_replaced_lock_refuses_and_partial_acquisition_unwinds(tmp_path):
    with recovery.runtime_locks([tmp_path]) as check:
        (tmp_path / "gateway.lock").rename(tmp_path / "old")
        (tmp_path / "gateway.lock").touch()
        with pytest.raises(recovery.RecoveryRefused, match="replaced"):
            check()
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "gateway.lock").symlink_to(tmp_path / "old")
    with pytest.raises(OSError):
        with recovery.runtime_locks([tmp_path, linked]):
            pytest.fail("symlink accepted")
    with recovery.runtime_locks([tmp_path]):
        pass


def test_fence_waits_natural_exit_and_preserves_obligation_until_resume(env):
    restored = {}
    with recovery.supervisor_fence(env.root, 5, restored) as check:
        assert env.dropin.read_bytes() == recovery.DROPIN_BYTES
        assert (env.root / "cache/core-update/crash-recovery.json").exists()
        check()
    assert restored == {"restored": True}
    assert not env.dropin.exists()
    assert (env.root / "cache/core-update/crash-recovery.json").exists()
    assert not any(call[0] in ("stop", "kill", "restart") for call in env.calls)


@pytest.mark.parametrize("field,value", [("NRestarts", "2"), ("Restart", "on-failure"),
    ("ActiveState", "inactive"), ("FragmentPath", "/other/unit"), ("ExecStart", "pinned")])
def test_unknown_pinned_or_deliberately_stopped_units_never_disarmed(env, field, value):
    env.state[field] = value
    with pytest.raises(recovery.RecoveryRefused):
        with recovery.supervisor_fence(env.root, 5, {}):
            pytest.fail("foreign unit admitted")
    assert env.calls == []
    assert not env.dropin.exists()


def test_live_unknown_process_never_becomes_settled(env):
    for field, value in (("MainPID", "123"), ("ControlPID", "45"), ("Job", "43/start"),
                         ("ActiveState", "active"), ("ControlGroup", "/unreadable/group")):
        state = dict(env.state, ActiveState="failed")
        state[field] = value
        assert not recovery.settled(state)


def test_timeout_restores_without_signalling(env, monkeypatch):
    original = recovery.systemctl

    def no_natural_exit(*args):
        original(*args)
        env.state.update(ActiveState="active", MainPID="123")
    monkeypatch.setattr(recovery, "systemctl", no_natural_exit)
    clock = iter([1, 10])
    monkeypatch.setattr(recovery.time, "monotonic", lambda: next(clock))
    restoration = {}
    with pytest.raises(recovery.RecoveryRefused, match="naturally"):
        with recovery.supervisor_fence(env.root, 5, restoration):
            pytest.fail("running process was stopped")
    assert restoration == {"restored": True}
    assert not env.dropin.exists()
    assert not any(call[0] in ("stop", "kill", "restart") for call in env.calls)


def test_foreign_replacement_retains_receipt_and_bytes(env):
    with pytest.raises(recovery.RecoveryRefused, match="foreign"):
        with recovery.supervisor_fence(env.root, 5, {}):
            env.dropin.write_bytes(b"foreign")
    assert env.dropin.read_bytes() == b"foreign"
    assert (env.root / "cache/core-update/crash-recovery.json").exists()


def fake_sync(env):
    return SimpleNamespace(HOME_DIR=env.root, CU_DIR=env.root / "cache/core-update",
        core_paused=lambda _: False, native_core_update=lambda: True,
        _host_setting=lambda *_: True, _try_flock=lambda _: Mock(),
        core_homes=lambda: [env.root], core_update_holds=lambda _: nullcontext(),
        _FENCED_GATEWAY_HOMES=set(), busy_work=list,
        apply_core_update=Mock(return_value=True), LAST_REFUSAL="test refusal")


def test_apply_only_inside_real_ownership_and_supervisor_fence(env):
    sync = fake_sync(env)

    def apply(*args, **kwargs):
        assert sync._FENCED_GATEWAY_HOMES == {env.root}
        assert env.dropin.exists()
        with pytest.raises(recovery.RecoveryRefused, match="ownership busy"):
            with recovery.runtime_locks([env.root]):
                pytest.fail("ownership escaped apply")
        assert kwargs == {"allow_unfenced": True}
        return True
    sync.apply_core_update.side_effect = apply
    recovery.recover(sync, 5)
    assert sync._FENCED_GATEWAY_HOMES == set()
    assert env.calls[-1] == ("start", recovery.UNIT)
    assert not (env.root / "cache/core-update/crash-recovery.json").exists()
    with recovery.runtime_locks([env.root]):
        pass


@pytest.mark.parametrize("busy,applied", [(["unknown gateway"], True), ([], False)])
def test_refusal_unwinds_scope_locks_and_resumes_original_unit(env, busy, applied):
    sync = fake_sync(env)
    sync.busy_work = lambda: busy
    sync.apply_core_update.return_value = applied
    with pytest.raises(recovery.RecoveryRefused):
        recovery.recover(sync, 5)
    assert sync._FENCED_GATEWAY_HOMES == set()
    assert sync.apply_core_update.call_count == (0 if busy else 1)
    assert env.calls[-1] == ("start", recovery.UNIT)
    assert not env.dropin.exists()
    with recovery.runtime_locks([env.root]):
        pass


@pytest.mark.parametrize("gate", ["pause", "unsupported", "permission", "drainer"])
def test_existing_permission_and_ownership_gates_run_before_mutation(env, gate):
    sync = fake_sync(env)
    if gate == "pause":
        sync.core_paused = lambda _: True
    elif gate == "unsupported":
        sync.native_core_update = lambda: False
    elif gate == "permission":
        sync._host_setting = lambda *_: False
    else:
        sync._try_flock = lambda _: None
    with pytest.raises(recovery.RecoveryRefused):
        recovery.recover(sync, 5)
    sync.apply_core_update.assert_not_called()
    assert env.calls == []


def test_later_dropin_and_fence_loss_refuse(env):
    env.state["DropInPaths"] = "/runtime/zzzzz-foreign.conf"
    with pytest.raises(recovery.RecoveryRefused, match="override"):
        with recovery.supervisor_fence(env.root, 5, {}):
            pytest.fail("later policy was accepted")
    assert env.calls == []
    env.state["DropInPaths"] = ""
    with recovery.supervisor_fence(env.root, 5, {}) as check:
        env.state["Restart"] = "always"
        with pytest.raises(recovery.RecoveryRefused, match="exclusion lost"):
            check()


def test_existing_obligation_never_stolen(env):
    receipt = env.root / "cache/core-update/crash-recovery.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text("prior-owner")
    with pytest.raises(recovery.RecoveryRefused, match="obligation"):
        with recovery.supervisor_fence(env.root, 5, {}):
            pytest.fail("old obligation stolen")
    assert receipt.read_text() == "prior-owner"
    assert env.calls == []


def test_native_disposable_supervisor_excludes_concurrent_start(tmp_path, monkeypatch):
    """Runs against a real user manager when available, never a real Hermes unit."""
    if sys.platform != "linux" or shutil.which("systemctl") is None:
        pytest.skip("Linux systemd proof")
    probe = subprocess.run(["systemctl", "--user", "show-environment"],
                           capture_output=True, timeout=5, check=False)
    if probe.returncode:
        pytest.skip("no native systemd user manager")
    root = tmp_path / ".hermes"
    launcher = root / "hermes-agent/.hermes/bin/hermes"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\nsleep 0.4\nexit 1\n")
    launcher.chmod(0o700)
    unit = f"hermes-recovery-proof-{uuid.uuid4().hex}.service"
    fragment = tmp_path / ".config/systemd/user" / unit
    fragment.parent.mkdir(parents=True)
    fragment.write_text(f"[Unit]\nStartLimitIntervalSec=0\n[Service]\nType=simple\n"
                        f"ExecStart={launcher} gateway run\nRestart=always\nRestartSec=0.2\n")
    monkeypatch.setattr(recovery, "UNIT", unit)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    restoration = {}
    try:
        recovery.systemctl("link", str(fragment))
        recovery.systemctl("daemon-reload")
        recovery.systemctl("start", unit)
        deadline = time.monotonic() + 15
        while int(recovery.properties()["NRestarts"]) < 3:
            assert time.monotonic() < deadline, "fixture never crash-looped"
            time.sleep(0.1)
        with recovery.runtime_locks([root]):
            with recovery.supervisor_fence(root, 10, restoration) as check:
                assert recovery.settled(recovery.properties())
                recovery.systemctl("start", unit)
                check()
                assert recovery.properties()["MainPID"] == "0"
        assert restoration == {"restored": True}
        assert recovery.properties()["Restart"] == "always"
        recovery.systemctl("start", unit)
        assert recovery.properties()["ActiveState"] in ("active", "activating")
    finally:
        # Only the named disposable fixture is stopped. Production recovery has
        # no stop/kill operation and never uses this test's cleanup authority.
        recovery.systemctl("stop", unit)
        recovery.systemctl("disable", unit)
        recovery.systemctl("daemon-reload")
        subprocess.run(["systemctl", "--user", "reset-failed", unit],
                       capture_output=True, timeout=10, check=False)
