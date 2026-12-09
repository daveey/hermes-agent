"""Launch the packaged desktop with a competing mutable install."""
import contextlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from aurora_cp import startup_cp


def _processes_under(home: Path) -> list[int]:
    """PIDs whose environment or cwd binds them to this throwaway HOME (Linux /proc)."""
    needle = str(home).encode()
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            environ = Path("/proc", entry, "environ").read_bytes()
            cwd = os.readlink(f"/proc/{entry}/cwd").encode()
        except OSError:
            continue
        if needle in environ or cwd.startswith(needle):
            found.append(int(entry))
    return found


desktop, expected = sys.argv[1:]
with tempfile.TemporaryDirectory(prefix="hermes-desktop-backend-") as temporary, contextlib.ExitStack() as stack:
    home = Path(temporary)
    hermes_home = home / ".hermes"
    legacy = hermes_home / "hermes-agent"
    (legacy / "hermes_cli").mkdir(parents=True)
    (legacy / "hermes_cli" / "main.py").touch()
    launcher = legacy / "venv" / "bin" / "hermes"
    launcher.parent.mkdir(parents=True)
    # The old runtime passes discovery but cannot initialize a session. It
    # must not win merely because it was installed before the Nix desktop.
    launcher.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if '--version' in sys.argv:\n"
        "    print('Hermes legacy fixture')\n"
        "    sys.exit(0)\n"
        "print('WRONG_BACKEND_SELECTED', flush=True)\n"
        "sys.exit(73)\n"
    )
    launcher.chmod(0o755)
    runtime = home / "runtime"
    runtime.mkdir(mode=0o700)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "HERMES_HOME": str(hermes_home),
        "HERMES_DISABLE_LAZY_INSTALLS": "1",
        "HERMES_DESKTOP_USER_DATA_DIR": str(home / "electron"),
        "XDG_RUNTIME_DIR": str(runtime),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "WLR_BACKENDS": "headless",
        "WLR_RENDERER": "pixman",
        "WLR_NO_HARDWARE_CURSORS": "1",
        "LANG": "C.UTF-8",
        "TZ": "UTC",
    }
    cp = stack.enter_context(startup_cp(hermes_home))
    # The transport consumes explicit process settings; the file also enrolls
    # home-scoped clients. Both point only at this owned loopback test server.
    env.update(cp.env)
    initialized = subprocess.run(
        [sys.executable, "-m", "hermes_cli.direct_cutover", "initialize",
         "--home", str(hermes_home), "--root-home", str(hermes_home),
         "--evidence", str(home / "enrollment-evidence")],
        cwd=home, env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert initialized.returncode == 0, initialized.stdout + initialized.stderr
    log_path = home / "desktop-output.log"
    with log_path.open("w") as log:
        child = subprocess.Popen(
            ["cage", "--", desktop, "--no-sandbox", "--disable-gpu", "--ozone-platform=wayland"],
            cwd=home, env=env, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                output = log_path.read_text()
                desktop_log = hermes_home / "logs" / "desktop.log"
                if desktop_log.exists():
                    output += desktop_log.read_text()
                assert "WRONG_BACKEND_SELECTED" not in output, output
                assert child.poll() is None, output
                # Desktop attaches to `hermes gateway ensure` (the daemon serves the dashboard), so
                # readiness is Desktop's own attach line, not a spawned `hermes serve` sentinel.
                if "[backend] Hermes gateway is ready" in output:
                    assert f"[backend] using existing Hermes CLI at {expected}" in output, output
                    assert cp.calls, "Packaged gateway did not contact its test control plane"
                    assert not cp.unhandled, cp.unhandled
                    print("PASS: packaged desktop selected its pinned backend over the mutable install")
                    break
                time.sleep(0.1)
            else:
                raise AssertionError(f"Desktop did not start its backend:\n{log_path.read_text()}")
        finally:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)
            # The desktop spawns its backend in its own session (hermes serve outlives a
            # window close on purpose), so killing cage's group leaves that gateway writing
            # under HERMES_HOME while the tempdir is removed. Stop everything still rooted
            # in this home before cleanup; the sandbox has no other processes to confuse.
            survivors = _processes_under(home)
            for pid in survivors:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 15
            while survivors and time.monotonic() < deadline:
                time.sleep(0.2)
                survivors = _processes_under(home)
            for pid in survivors:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
