"""Real hook I/O must finish when the hook exits, not when its helpers exit."""

import os
import signal
import sys
import time

import pytest

from agent import shell_hooks
from tests.e2e.core.dashboard import _reaper


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("returncode", [0, 1, 2])
def test_background_helper_does_not_hold_hook_capture_open(tmp_path, returncode):
    script = tmp_path / "hook.sh"
    marker = tmp_path / "helper.pid"
    script.write_text(
        "sleep 30 &\n"
        f'echo $! > "{marker}"\n'
        "printf '{\"context\":\"ready\"}'\n"
        "printf 'refused: policy violation\\n' >&2\n"
        f"exit {returncode}\n",
        encoding="utf-8",
    )
    spec = shell_hooks.ShellHookSpec(
        event="pre_tool_call", command=f'/bin/sh "{script}"', timeout=4,
    )
    _reaper.adopt_orphans()
    try:
        start = time.monotonic()
        result = shell_hooks.run_once(spec, {"tool_name": "terminal"})
        elapsed = time.monotonic() - start
        assert elapsed < 2, result
        assert result["timed_out"] is False
        assert result["error"] is None
        assert result["returncode"] == returncode
        assert result["stdout"] == '{"context":"ready"}'
        assert result["stderr"] == "refused: policy violation\n"
        if returncode == 2:
            assert result["parsed"] == {"action": "block", "message": "refused: policy violation"}
        pid = int(marker.read_text())
        assert _reaper.start_time(pid) is not None, "successful exit must preserve its helper"
    finally:
        if marker.exists():
            pid = int(marker.read_text())
            if _reaper.start_time(pid) is not None:
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        _reaper.release_orphans()


def test_large_unicode_payload_and_output_are_preserved(tmp_path):
    script = tmp_path / "echo.py"
    script.write_text(
        "import sys\n"
        "payload = sys.stdin.read()\n"
        "sys.stdout.buffer.write(payload.encode('utf-8') + b'\\r\\n')\n"
        "sys.stderr.buffer.write(b'bad byte: \\xff\\r\\n')\n",
        encoding="utf-8",
    )
    payload = '{"message":"' + "héllo 🌎" * 20000 + '"}'
    spec = shell_hooks.ShellHookSpec(
        event="pre_tool_call", command=f'"{sys.executable}" "{script}"', timeout=5,
    )
    result = shell_hooks._spawn(spec, payload)
    assert result["error"] is None
    assert result["returncode"] == 0
    assert result["stdout"] == payload + "\n"
    assert result["stderr"] == "bad byte: �\n"
