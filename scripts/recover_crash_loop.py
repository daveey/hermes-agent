#!/usr/bin/env python3
"""Opt-in Linux gateway startup recovery through the installed hermes-sync apply.

This file is stdlib-only so reviewed, landed bytes can bootstrap an older install.
It never signals a gateway. Kernel runtime ownership, not an old zero counter,
proves that no gateway runtime is serving work. See docs/crash-loop-recovery.md.
"""
from __future__ import annotations

import argparse

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager

UNIT = "hermes-gateway.service"
DROPIN_NAME = "zzzz-hermes-crash-recovery.conf"
DROPIN_BYTES = b"[Unit]\nConditionPathExists=/dev/null/hermes-crash-recovery\n[Service]\nRestart=no\n"


class RecoveryRefused(RuntimeError):
    """No recovery apply was authorized."""


def systemctl(*args):
    result = subprocess.run(["systemctl", "--user", *args], capture_output=True,
                            text=True, timeout=15, check=True)
    return result.stdout


def properties():
    fields = ("LoadState", "ActiveState", "SubState", "MainPID", "ControlPID", "ControlGroup",
              "Restart", "NRestarts", "FragmentPath", "DropInPaths", "ExecStart", "Job")
    text = systemctl("show", UNIT, *(f"--property={field}" for field in fields))
    props = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if set(props) != set(fields) or props["LoadState"] != "loaded":
        raise RecoveryRefused("incomplete supervisor inventory")
    return props


def settled(props):
    if (props["ActiveState"] not in ("inactive", "failed") or props["MainPID"] != "0"
            or props["ControlPID"] != "0" or props["Job"]):
        return False
    group = props["ControlGroup"]
    if not group:
        return True
    path = Path("/sys/fs/cgroup") / group.lstrip("/")
    try:
        files = [path / "cgroup.procs", *path.glob("**/cgroup.procs")]
        return all(not file.read_text(encoding="utf-8-sig").strip() for file in files)
    except OSError:
        return False


@contextmanager
def runtime_locks(homes):
    """Same exclusive flock/inode boundary taken before GatewayRunner startup.

    Do not rewrite publications or lock records. Acquiring one while a runtime
    owns it fails, even if the publication says zero, is dead, or is malformed.
    """
    import fcntl

    with ExitStack() as stack:
        identities = []
        for home in sorted(set(homes)):
            path = home / "gateway.lock"
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            stack.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RecoveryRefused(f"runtime ownership busy: {home}") from exc
            info = os.fstat(fd)
            identities.append((path, fd, info.st_dev, info.st_ino))

        def recheck():
            for path, fd, device, inode in identities:
                info = path.stat(follow_symlinks=False)
                if (info.st_dev, info.st_ino) != (device, inode) or os.fstat(fd).st_ino != inode:
                    raise RecoveryRefused(f"runtime lock replaced: {path}")
        recheck()
        yield recheck


def write_receipt(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream)
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def supervisor_fence(root, timeout, restoration):
    """Disarm future starts, wait for natural exit, never stop/kill a process.

    A durable restoration obligation precedes the temporary runtime drop-in.
    Abrupt helper death retains that obligation; another invocation fails closed
    rather than silently stealing it. The operator can restore exact owned bytes
    after establishing the prior apply is settled (documented recovery).
    """
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))  # windows-footgun: ok -- Linux-only recovery
    dropin = runtime / "systemd/user" / f"{UNIT}.d" / DROPIN_NAME
    receipt = root / "cache/core-update/crash-recovery.json"
    before = properties()
    fragment = Path.home() / ".config/systemd/user" / UNIT
    if (Path(before["FragmentPath"]).resolve() != fragment.resolve() or before["Restart"] != "always"
            or before["ActiveState"] not in ("active", "activating")
            or int(before["NRestarts"]) < 3):
        raise RecoveryRefused("not an owned, repeatedly restarting user gateway")
    # Exact default install only: never turn a pinned/foreign ExecStart into ours.
    launcher = str(root / "hermes-agent/.hermes/bin/hermes")
    if f"path={launcher} ; argv[]={launcher} gateway run ;" not in before["ExecStart"]:
        raise RecoveryRefused("pinned, wrapped or unknown gateway command")
    if any(Path(path).name >= DROPIN_NAME for path in before["DropInPaths"].split()):
        raise RecoveryRefused("later supervisor policy could override recovery conditions")
    if dropin.exists() or dropin.is_symlink() or receipt.exists():
        raise RecoveryRefused("existing recovery obligation; inspect it before retry")
    receipt.parent.mkdir(parents=True, exist_ok=True)
    write_receipt(receipt, {"version": 1, "pid": os.getpid(), "unit": UNIT,
                            "dropin": str(dropin), "created_at": time.time()})
    try:
        dropin.parent.mkdir(parents=True, exist_ok=True)
        with dropin.open("xb") as stream:
            stream.write(DROPIN_BYTES)
            stream.flush()
            os.fsync(stream.fileno())
        systemctl("daemon-reload")
        deadline = time.monotonic() + timeout
        while True:
            props = properties()
            if props["Restart"] != "no" or str(dropin) not in props["DropInPaths"].split():
                raise RecoveryRefused("supervisor fence did not become effective")
            if settled(props):
                break
            if time.monotonic() >= deadline:
                raise RecoveryRefused("gateway did not exit naturally within recovery bound")
            time.sleep(0.2)

        def recheck():
            props = properties()
            expected = before["DropInPaths"].split() + [str(dropin)]
            if (dropin.read_bytes() != DROPIN_BYTES or not settled(props)
                    or props["Restart"] != "no" or props["DropInPaths"].split() != expected):
                raise RecoveryRefused("supervisor exclusion lost")
        recheck()
        yield recheck
    finally:
        # Never remove a foreign replacement. Keep the receipt on any failure.
        if dropin.exists():
            if dropin.read_bytes() != DROPIN_BYTES:
                raise RecoveryRefused("foreign recovery drop-in; restoration still owed")
            dropin.unlink()
        systemctl("daemon-reload")
        restoration["restored"] = True


def load_sync(root):
    path = root / "sync-runner/hermes-sync"
    loader = importlib.machinery.SourceFileLoader("crash_recovery_sync", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    if spec is None:
        raise RecoveryRefused("cannot load installed sync runner")
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    if module.HOME_DIR != root or module.CORE != root / "hermes-agent":
        raise RecoveryRefused("sync runner is not the standard installation")
    return module


def recover(sync, timeout):
    root = sync.HOME_DIR
    if sync.core_paused("crash-loop recovery") or not sync.native_core_update():
        raise RecoveryRefused("paused or unsupported native installation")
    if not sync._host_setting("auto_core_update", True):
        raise RecoveryRefused("automatic core update permission is disabled")
    # Serialize with scheduled drains before touching supervisor policy.
    drain = sync._try_flock(sync.CU_DIR / "drain.lock")
    if drain is None:
        raise RecoveryRefused("another drainer owns recovery; retry after it settles")
    restoration = {}
    try:
        homes = sync.core_homes()
        with runtime_locks(homes) as check_locks:
            check_locks()
            # The owned holds still gate legacy independent admissions. Native
            # gateways are excluded by their real runtime locks, not these markers.
            with sync.core_update_holds(homes):
                with supervisor_fence(root, timeout, restoration) as check_supervisor:
                    prior = set(sync._FENCED_GATEWAY_HOMES)
                    try:
                        check_locks()
                        check_supervisor()
                        sync._FENCED_GATEWAY_HOMES.update(homes)
                        # Existing census still rejects malformed publications,
                        # live replacement PIDs, other work, pins and permissions.
                        if sync.busy_work():
                            raise RecoveryRefused("independent work remains busy")
                        check_locks()
                        check_supervisor()
                        if not sync.apply_core_update([], "crash-recovery", False, allow_unfenced=True):
                            raise RecoveryRefused(f"apply refused: {sync.LAST_REFUSAL}")
                    finally:
                        sync._FENCED_GATEWAY_HOMES.clear()
                        sync._FENCED_GATEWAY_HOMES.update(prior)
    finally:
        try:
            # Drop maintenance ownership BEFORE restoring the supervised run,
            # including an apply refusal or a natural-exit timeout.
            if restoration.get("restored"):
                systemctl("start", UNIT)
                (root / "cache/core-update/crash-recovery.json").unlink()
        finally:
            drain.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--within-seconds", type=int, default=60)
    args = parser.parse_args()
    if sys.platform != "linux" or not 5 <= args.within_seconds <= 120:
        parser.error("Linux only; natural-exit budget must be 5..120 seconds")
    root = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").resolve()
    recover(load_sync(root), args.within_seconds)


if __name__ == "__main__":
    main()
