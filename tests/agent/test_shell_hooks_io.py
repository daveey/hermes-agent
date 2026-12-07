"""Real hook I/O must finish when the hook exits, not when its helpers exit."""

import json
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


@pytest.mark.parametrize("fail_closed", [False, True])
def test_surrogate_payload_still_executes_hook_decision(tmp_path, fail_closed):
    script = tmp_path / "refuse.py"
    script.write_text(
        "import json, sys\n"
        "payload = json.load(sys.stdin)\n"
        "print(json.dumps({'action': 'block', 'message': payload['tool_input']['path']}))\n",
        encoding="utf-8",
    )
    spec = shell_hooks.ShellHookSpec(
        event="pre_tool_call", command=f'"{sys.executable}" "{script}"',
        timeout=5, fail_closed=fail_closed,
    )
    result = shell_hooks.run_once(spec, {"tool_name": "terminal", "args": {"path": "bad-\udcff"}})
    assert result["error"] is None
    assert result["timed_out"] is False
    assert result["returncode"] == 0
    assert json.loads(result["stdout"]) == {"action": "block", "message": "bad-?"}
    assert result["parsed"] == {"action": "block", "message": "bad-?"}
