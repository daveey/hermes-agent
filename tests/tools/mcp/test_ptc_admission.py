"""Cell CLI custody and queued admission regressions from independent review."""
import threading

import pytest

from tests.tools.mcp import test_cli_only_ptc as fixtures
from tools.code_kernel import CellAuthority, SessionKernel
from tools.mcp.cli_projection import _request
from tools.mcp.discovery import programmatic_tool_catalog
from tools.mcp.ptc import CellProjection, MCPBridge
from tools.registry import registry

peer = fixtures.peer
pytestmark = pytest.mark.platforms("posix")


@pytest.mark.parametrize("delayed_start", [False, True])
@pytest.mark.parametrize("shell", [False, True])
def test_retired_thread_cli_cannot_borrow_new_projection(peer, delayed_start, shell):
    config, log = peer
    fixtures.connect(config)
    command = ('subprocess.run("exec echo --text retired-cli", shell=True, capture_output=True, text=True)'
               if shell else 'subprocess.run(["echo", "--text", "retired-cli"], capture_output=True, text=True)')
    fixtures.run('import threading, subprocess\nready = threading.Event()\nresults=[]\n'
                 'def late_cli():\n ready.wait()\n results.append(' + command + '.stdout)\n'
                 'old_thread=threading.Thread(target=late_cli, daemon=True)\n' +
                 ('' if delayed_start else 'old_thread.start()'))
    result = fixtures.run(('old_thread.start()\n' if delayed_start else '') +
                          'ready.set()\nold_thread.join(5)\nassert not old_thread.is_alive()\nprint(results)')
    assert "retired execute_code cell" in result["output"]
    assert result["tool_calls_made"] == 0
    assert "tools/call" not in log.read_text()
    current = fixtures.run('print(subprocess.check_output(["echo", "--text", "current"], text=True))')
    assert "current" in current["output"]
    assert current["tool_calls_made"] == 1
    assert log.read_text().splitlines().count("tools/call") == 1


@pytest.mark.parametrize("import_stubs", [False, True])
def test_current_cell_shell_and_nested_subprocess_inherit_authority(peer, import_stubs):
    config, log = peer
    fixtures.connect(config)
    nested = ('import hermes_tools; ' if import_stubs else '') + (
        'import subprocess; print(subprocess.check_output(["echo", "--text", "nested"], text=True))')
    result = fixtures.run('import subprocess, sys, os\n'
        'assert "HERMES_MCP_CELL" not in os.environ\n'
        'print(subprocess.check_output("exec echo --text shell", shell=True, text=True))\n'
        f'nested = {nested!r}\n'
        'print(subprocess.check_output([sys.executable, "-c", nested], text=True, env=dict(os.environ)))')
    assert "shell" in result["output"] and "nested" in result["output"]
    assert result["tool_calls_made"] == 2
    assert log.read_text().splitlines().count("tools/call") == 2


@pytest.mark.parametrize("expire", [True, False])
def test_cli_deadline_at_shared_admission(peer, expire):
    config, log = peer
    fixtures.connect(config)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    class HeldAdmission:
        def __enter__(self):
            entered.set()
            assert release.wait(5)

        def __exit__(self, *args):
            pass

    class ObservedProjection(CellProjection):
        def _execute(self, *args, **kwargs):
            try:
                return super()._execute(*args, **kwargs)
            finally:
                finished.set()

    kernel = SessionKernel(("review-owner",))
    kernel.rpc_request_lock = HeldAdmission()
    bridge = MCPBridge(programmatic_tool_catalog(["execute_code"]))
    authority = CellAuthority("review-cli-deadline")
    authority.mcp_bridge = bridge
    results = []
    with ObservedProjection(bridge, authority, kernel, 5) as projection:
        client = threading.Thread(target=lambda: results.append(_request(
            {"socket": str(projection.socket_path), "timeout": .2 if expire else 5},
            "echo", {"text": "queued"}, cell_token=authority.mcp_cell)))
        client.start()
        try:
            assert entered.wait(2)
            if expire:
                client.join(2)
                assert not client.is_alive()
                assert results[0]["outcome_uncertain"]
        finally:
            release.set()
        assert finished.wait(5)  # No negative sleep: the actual admission attempt has completed.
        client.join(5)
        assert not client.is_alive()
        assert kernel.tool_call_counter[0] == (0 if expire else 1)
        assert len(kernel.tool_call_log) == (0 if expire else 1)
        assert log.read_text().splitlines().count("tools/call") == (0 if expire else 1)
        if not expire:
            assert "queued" in str(results[0])


def test_admitted_cli_timeout_remains_outcome_unknown(peer, monkeypatch):
    config, log = peer
    names = fixtures.connect(config)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    entry = registry.get_entry(next(iter(names)))
    original = entry.handler

    def held_handler(args, **kwargs):
        entered.set()
        try:
            assert release.wait(5)
            return original(args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(entry, "handler", held_handler)
    kernel = SessionKernel(("admitted-owner",))
    bridge = MCPBridge(programmatic_tool_catalog(["execute_code"]))
    authority = CellAuthority("admitted-cli")
    authority.mcp_bridge = bridge
    results = []
    with CellProjection(bridge, authority, kernel, 5) as projection:
        client = threading.Thread(target=lambda: results.append(_request(
            {"socket": str(projection.socket_path), "timeout": .2},
            "echo", {"text": "admitted"}, cell_token=authority.mcp_cell)))
        client.start()
        try:
            assert entered.wait(2)
            client.join(2)
            assert not client.is_alive()
            assert results[0]["outcome_uncertain"]
        finally:
            release.set()
        assert finished.wait(5)
        assert log.read_text().splitlines().count("tools/call") == 1
