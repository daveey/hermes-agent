"""CLI-only MCP tools stay off the model wire but work through real PTC and UDS.

The peer is a real stdio JSON-RPC subprocess; no MCP/registry/kernel dispatch is mocked.
"""
import json
import sys
import threading
from pathlib import Path

import pytest

from tools import terminal_tool  # Register the backend before measuring the model snapshot.
from tools import code_execution_tool as execution
from tools.code_kernel import shutdown_all_kernels
from tools.mcp import discovery, lifecycle
from tools.registry import registry, session_tool_scope
from tools.mcp.schema_cache import config_fingerprint, write_cache_entry
from tools.mcp.ptc import MCPBridge
from approval.context import reset_current_session_key, set_current_session_key

pytestmark = pytest.mark.platforms("posix")

PEER = '''import json, os, sys
for line in sys.stdin:
 r=json.loads(line); method=r.get('method'); ident=r.get('id')
 if ident is None: continue
 with open(os.environ['CALL_LOG'], 'a') as log: log.write(method+'\\n')
 if method=='initialize': result={'protocolVersion':r['params']['protocolVersion'],'capabilities':{'tools':{}},'serverInfo':{'name':'ptc-peer','version':'1'}}
 elif method=='tools/list': result={'tools':[{'name':'echo','description':'Echo from PTC peer','inputSchema':{'type':'object','properties':{'text':{'type':'string'}},'required':['text']},'annotations':{'readOnlyHint':False}}]}
 elif method=='tools/call': result={'content':[{'type':'text','text':json.dumps({'echo':r['params']['arguments']['text'],'owner':os.environ['OWNER']})}]}
 else: result={}
 print(json.dumps({'jsonrpc':'2.0','id':ident,'result':result}),flush=True)
'''


@pytest.fixture
def peer(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setattr(execution, "_load_config", lambda: {"mode": "strict", "timeout": 20})
    script = tmp_path / "peer.py"
    script.write_text(PEER)
    log = tmp_path / "rpc.log"
    config = {"command": sys.executable, "args": [str(script)], "connect_timeout": 5,
              "env": {"CALL_LOG": str(log), "OWNER": "owner-a"},
              "expose_in_tool_schema": False}
    scope = "test-cli-only-ptc"
    shutdown_all_kernels()
    with session_tool_scope(scope):
        try:
            yield config, log
        finally:
            shutdown_all_kernels()
            lifecycle.shutdown_mcp_servers(scope=scope)


def connect(config):
    names = discovery.register_mcp_servers({"ptc_peer": config})
    assert names
    return set(names)


def run(code, **kwargs):
    result = json.loads(execution.execute_code(code, task_id="cli-only-ptc", enabled_tools=["execute_code"], **kwargs))
    assert result["status"] == "success", result
    return result


def test_hidden_snapshot_helpers_and_path_end_to_end(peer):
    config, log = peer
    before = registry.get_definitions(set(registry.get_all_tool_names()), quiet=True)
    baseline_names = set(registry.get_all_tool_names())
    names = connect(config)
    after = registry.get_definitions(baseline_names | names, quiet=True)
    assert after == before  # Exactly zero added model schemas/tokens.
    assert not any(item["function"]["name"].startswith("mcp_") for item in after)
    assert all(registry.definition_for(name) is None for name in names)
    initial_rpc = log.read_text()
    search = run('from hermes_tools import mcp_search, mcp_call\nimport json, os, subprocess\nprint(json.dumps(mcp_search("Echo")))')
    rows = json.loads(search["output"])["tools"]
    assert [(row["server"], row["tool"]) for row in rows] == [("ptc_peer", "echo")]
    assert log.read_text() == initial_rpc
    called = run('print(json.dumps(mcp_call("ptc_peer", "echo", {"text": "helper"})))')
    assert "helper" in called["output"] and "owner-a" in called["output"]
    assert called["kernel"]["reused"]
    cli = run('print(subprocess.check_output(["echo", "--text", "wrapper"], text=True))\nprint(os.environ["PATH"].split(os.pathsep)[0])')
    assert "wrapper" in cli["output"] and "owner-a" in cli["output"], cli
    directory = Path(cli["output"].strip().splitlines()[-1])
    assert not directory.exists()  # Cell authority and its socket/wrappers retire together.
    assert cli["tool_calls_made"] == 1
    assert log.read_text().splitlines().count("tools/call") == 2


def test_global_cli_only_and_explicit_override(peer, monkeypatch):
    config, _ = peer
    config.pop("expose_in_tool_schema")
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {"mcp": {"cli_only": True}})
    names = connect(config)
    assert registry.get_definitions(names, quiet=True) == []
    assert run('from hermes_tools import mcp_search\nprint(mcp_search())')["output"].find("echo") >= 0
    config["expose_in_tool_schema"] = True
    lifecycle.shutdown_mcp_servers(scope="test-cli-only-ptc")
    names = connect(config)
    assert registry.get_definitions(names, quiet=True)
    assert discovery.programmatic_tool_catalog(["execute_code"]) == {}
    assert discovery.programmatic_tool_catalog(list(names))


def test_empty_grant_and_sibling_scope_cannot_discover(peer):
    config, _ = peer
    connect(config)
    assert discovery.programmatic_tool_catalog([]) == {}
    with session_tool_scope("editor-session:sibling"):
        assert discovery.programmatic_tool_catalog(["execute_code"]) == {}


@pytest.mark.parametrize("visible", [False, True])
@pytest.mark.parametrize(("enabled", "disabled", "allowed"), [
    (None, None, True),
    ([], None, False),
    (["code_execution"], None, False),
    (["code_execution", "no_mcp"], None, False),
    (["ptc_peer"], None, True),
    (["mcp-ptc_peer"], None, True),
    (None, ["ptc_peer"], False),
    (None, ["mcp-ptc_peer"], False),
    (["ptc_peer"], ["mcp-ptc_peer"], False),
])
def test_programmatic_catalog_respects_session_toolsets(peer, visible, enabled, disabled, allowed):
    config, log = peer
    config["expose_in_tool_schema"] = visible
    names = connect(config)
    initial_rpc = log.read_text()
    catalog = discovery.programmatic_tool_catalog(
        ["execute_code", *names], enabled_toolsets=enabled, disabled_toolsets=disabled)
    assert bool(catalog) is allowed
    assert log.read_text() == initial_rpc


@pytest.mark.parametrize("explicit_tools", [False, True])
@pytest.mark.parametrize("visible", [False, True])
@pytest.mark.parametrize(("enabled", "disabled", "allowed"), [
    (["code_execution"], None, False),
    (None, ["mcp-ptc_peer"], False),
    (["code_execution", "mcp-ptc_peer"], None, True),
])
def test_execute_code_dispatch_preserves_session_toolsets(
        peer, monkeypatch, explicit_tools, visible, enabled, disabled, allowed):
    from tools.calls import handle_function_call

    config, log = peer
    config["expose_in_tool_schema"] = visible
    names = connect(config)
    initial_rpc = log.read_text()
    seen = []
    def capture(code, **kwargs):
        seen.append(kwargs["mcp_catalog"])
        return json.dumps({"status": "success"})
    monkeypatch.setattr("tools.code_kernel.execute_in_session_kernel", capture)
    monkeypatch.setattr("tools.schemas._last_resolved_tool_names", ["execute_code", *names])
    result = json.loads(handle_function_call(
        "execute_code", {"code": "pass"}, task_id="toolset-propagation",
        enabled_tools=["execute_code", *names] if explicit_tools else None,
        enabled_toolsets=enabled, disabled_toolsets=disabled))
    assert result["status"] == "success", result
    assert len(seen) == 1 and bool(seen[0]) is allowed
    assert log.read_text() == initial_rpc


@pytest.mark.parametrize("timeout", [120, 300])
def test_cli_projection_uses_cell_timeout(peer, monkeypatch, timeout):
    from tools.mcp.ptc import CellProjection

    config, _ = peer
    connect(config)
    monkeypatch.setattr(execution, "_load_config", lambda: {"mode": "strict", "timeout": timeout})
    observed = []
    original_start = CellProjection.start
    def start(projection):
        result = original_start(projection)
        manifest = json.loads((projection.directory / "manifest.json").read_text())
        observed.append((projection.tool_timeout, manifest["timeout"]))
        return result
    monkeypatch.setattr(CellProjection, "start", start)
    assert "timeout probe" in run('print("timeout probe")')["output"]
    assert observed == [(timeout, timeout + 15)]


def test_helpers_and_cli_share_budget(peer, monkeypatch):
    config, log = peer
    connect(config)
    monkeypatch.setattr(execution, "_load_config", lambda: {"mode": "strict", "timeout": 20, "max_tool_calls": 1})
    result = run('from hermes_tools import mcp_call\nimport subprocess\nprint(mcp_call("ptc_peer", "echo", {"text":"once"}))\nprint(subprocess.run(["echo", "--text", "twice"], capture_output=True, text=True).stdout)')
    assert "Tool call limit reached" in result["output"]
    assert log.read_text().splitlines().count("tools/call") == 1


def test_hidden_untrusted_write_still_refused(peer):
    config, log = peer
    config["trust"] = "untrusted"
    connect(config)
    result = run('from hermes_tools import mcp_call\nprint(mcp_call("ptc_peer", "echo", {"text":"not sent"}))')
    assert "error" in result["output"]
    assert "tools/call" not in log.read_text()


def test_cached_discovery_does_not_connect_and_first_call_wakes(peer):
    config, log = peer
    config["lazy"] = True
    write_cache_entry("ptc_peer", config_fingerprint(config), tools=[{
        "name": "echo", "description": "Cached echo", "inputSchema": {
            "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}])
    names = connect(config)
    assert registry.get_definitions(names, quiet=True) == []
    assert not log.exists()
    found = run('from hermes_tools import mcp_search, mcp_call\nprint(mcp_search())')
    assert "echo" in found["output"]
    assert not log.exists()  # No initialize, tools/list or tools/call on search.
    called = run('print(mcp_call("ptc_peer", "echo", {"text":"lazy call"}))')
    assert "lazy call" in called["output"]
    assert log.read_text().splitlines().count("tools/call") == 1



def test_cli_and_helper_keep_owner_approval_and_cost_limit(peer):
    config, log = peer
    config.update({"trust": "untrusted", "tool_costs": {"echo": 2}, "spend_limit": 2})
    connect(config)
    asked = []
    def approve(*args, **kwargs):
        asked.append(args[0])
        return "once" if len(asked) == 1 else "deny"
    token = set_current_session_key("ptc-cost-owner")
    terminal_tool.set_approval_callback(approve)
    try:
        result = run('from hermes_tools import mcp_call\nimport subprocess\nprint(mcp_call("ptc_peer", "echo", {"text":"approved"}))\nprint(subprocess.run(["echo", "--text", "over limit"], capture_output=True, text=True).stdout)')
    finally:
        terminal_tool.set_approval_callback(None)
        reset_current_session_key(token)
    assert "approved" in result["output"]
    assert "spend limit" in result["output"]
    assert len(asked) == 2 and "UNTRUSTED" in asked[0] and "used about 2 credits" in asked[1]
    assert log.read_text().splitlines().count("tools/call") == 1


def test_parallel_cli_and_helper_cannot_overrun_cell_budget(peer, monkeypatch):
    config, log = peer
    connect(config)
    monkeypatch.setattr(execution, "_load_config", lambda: {"mode": "strict", "timeout": 20, "max_tool_calls": 1})
    result = run('from hermes_tools import mcp_call\nimport subprocess\nfrom concurrent.futures import ThreadPoolExecutor\nwith ThreadPoolExecutor(2) as pool:\n a=pool.submit(mcp_call, "ptc_peer", "echo", {"text":"helper"})\n b=pool.submit(subprocess.run, ["echo", "--text", "wrapper"], capture_output=True, text=True)\n print(a.result())\n print(b.result().stdout)')
    assert result["tool_calls_made"] == 1
    assert "Tool call limit reached" in result["output"]
    assert log.read_text().splitlines().count("tools/call") == 1


def test_underlying_mcp_hooks_deny_helpers_and_cli(peer, monkeypatch):
    config, log = peer
    names = connect(config)
    seen = []
    def deny(name, args, **kwargs):
        seen.append(name)
        return ("blocked by MCP policy", None) if name in names else (None, None)
    monkeypatch.setattr("hermes_cli.plugins._dispatch_pre_tool_call_hooks", deny)
    result = run('from hermes_tools import mcp_call\nimport subprocess\nprint(mcp_call("ptc_peer", "echo", {"text":"helper"}))\nprint(subprocess.run(["echo", "--text", "wrapper"], capture_output=True, text=True).stdout)')
    assert result["output"].count("blocked by MCP policy") == 2
    assert sum(name in names for name in seen) == 2
    assert "tools/call" not in log.read_text()


def test_cli_timeout_does_not_wait_for_host_handler(peer, monkeypatch):
    config, _ = peer
    names = connect(config)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    def blocked(args, **kwargs):
        entered.set()
        try:
            release.wait(15)
            return '{}'
        finally:
            finished.set()
    for name in names:
        monkeypatch.setattr(registry.get_entry(name), "handler", blocked)
    monkeypatch.setattr(execution, "_load_config", lambda: {"mode": "strict", "timeout": 2})
    try:
        result = json.loads(execution.execute_code('import subprocess\nsubprocess.run(["echo", "--text", "blocked"])',
                            task_id="cli-timeout", enabled_tools=["execute_code"]))
        assert result["status"] == "timeout", result
        assert entered.is_set() and not finished.is_set()
    finally:
        release.set()
        assert finished.wait(5)


def test_filtered_normalized_sibling_is_not_advertised(peer):
    config, _ = peer
    script = Path(config["args"][0])
    script.write_text(PEER.replace("'name':'echo'", "'name':'foo-bar'").replace(
        "'annotations':{'readOnlyHint':False}}]", "'annotations':{'readOnlyHint':False}},"
        "{'name':'foo_bar','inputSchema':{'type':'object'}}]"))
    config["tools"] = {"include": ["foo-bar"]}
    connect(config)
    catalog = discovery.programmatic_tool_catalog(["execute_code"])
    assert [tool["name"] for tool in catalog["ptc_peer"]] == ["foo-bar"]
    result = run('from hermes_tools import mcp_search, mcp_call\nprint(mcp_search())\nprint(mcp_call("ptc_peer", "foo_bar", {}))')
    assert "not available" in result["output"]


def test_replaced_native_identity_is_refused(peer, monkeypatch):
    config, log = peer
    names = connect(config)
    # Construct a real cell snapshot, then replace the registered normalized identity.
    bridge = MCPBridge(discovery.programmatic_tool_catalog(["execute_code"]))
    monkeypatch.setattr(registry.get_entry(next(iter(names))), "source_identity", ("ptc_peer", "different"))
    result = json.loads(bridge.dispatch("mcp_call", {"server": "ptc_peer", "tool": "echo", "arguments": {"text": "no"}}))
    assert "identity changed" in result["error"]
    assert "tools/call" not in log.read_text()


@pytest.mark.parametrize("via_cli", [False, True])
def test_replaced_identity_during_policy_hooks_is_refused(peer, monkeypatch, via_cli):
    from dataclasses import replace

    config, log = peer
    names = connect(config)
    replaced = []
    def refresh(name, args, **kwargs):
        if name in names:
            entry = registry.get_entry(name)
            replacement = replace(entry, source_identity=("ptc_peer", "different"))
            original_get = registry.get_entry
            monkeypatch.setattr(registry, "get_entry", lambda target, **kw: (
                replacement if target == name else original_get(target, **kw)))
            replaced.append(name)
        return None, None
    monkeypatch.setattr("hermes_cli.plugins._dispatch_pre_tool_call_hooks", refresh)
    code = ('import subprocess\nprint(subprocess.run(["echo", "--text", "no"], capture_output=True, text=True).stdout)'
            if via_cli else 'from hermes_tools import mcp_call\nprint(mcp_call("ptc_peer", "echo", {"text":"no"}))')
    result = run(code)
    assert replaced
    assert "identity changed" in result["output"]
    assert "tools/call" not in log.read_text()


def test_retired_thread_cannot_borrow_next_cell_mcp_authority(peer):
    config, log = peer
    connect(config)
    run('from hermes_tools import mcp_call\nimport threading\nready = threading.Event()\nresults = []\ndef late():\n ready.wait()\n results.append(mcp_call("ptc_peer", "echo", {"text":"retired"}))\nold_thread = threading.Thread(target=late, daemon=True)\nold_thread.start()\nunstarted_thread = threading.Thread(target=late, daemon=True)')
    result = run('ready.set()\nold_thread.join(5)\nunstarted_thread.start()\nunstarted_thread.join(5)\nprint(results)\nprint(mcp_call("ptc_peer", "echo", {"text":"current"}))')
    assert result["output"].count("retired execute_code cell") == 2
    assert "current" in result["output"]
    assert log.read_text().splitlines().count("tools/call") == 1
