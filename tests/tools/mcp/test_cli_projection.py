"""Real wrapper subprocess / UDS tests; MCP transport alone is simulated."""
import asyncio
import json
import socket
import stat
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.secret_scope import get_secret, reset_secret_scope, set_secret_scope
from agent.runtime_scope import bind_profile_scope
from approval.context import reset_current_session_key, set_current_session_key
from hermes_constants import get_hermes_home
from hermes_scope import Principal, Scope, pop_state, push_state
from tools.mcp import cli_projection as cli
from tools.mcp import client, costs, handlers, loop, registration
from tools.registry import current_session_tool_scope, session_tool_scope
from tools import terminal_tool


def tool(name="echo", **extra):
    return {"name": name, "description": "Echo a value", "inputSchema": {
        "type": "object", "properties": {"text": {"type": "string"},
        "count": {"type": "integer"}, "enabled": {"type": "boolean"},
        "options": {"type": "object"}}}, **extra}


def run_wrapper(projection, name, *arguments):
    return subprocess.run([str(projection.directory / name), *arguments],
                          capture_output=True, text=True, timeout=15, check=False)


@pytest.fixture
def transport(monkeypatch):
    rpc = AsyncMock(return_value=SimpleNamespace(
        content=[SimpleNamespace(type="text", text='{"ok":true}')], isError=False,
        structuredContent=None))
    server = SimpleNamespace(session=SimpleNamespace(call_tool=rpc), _rpc_lock=None)
    for name in ("_server_error_counts", "_server_trust_levels", "_tool_read_only_hints", "_server_cost_policies"):
        monkeypatch.setattr(client, name, {})
    monkeypatch.setattr(client, "_servers", {"srv": server})
    monkeypatch.setattr(client, "_mcp_registry_scope", lambda: None)
    client._server_trust_levels["srv"] = "full"

    def run(coro_or_factory, timeout=30):
        async def invoke():
            for connected in client._servers.values():
                connected._rpc_lock = asyncio.Lock()
            coro = coro_or_factory() if callable(coro_or_factory) else coro_or_factory
            return await coro
        return asyncio.run(invoke())

    monkeypatch.setattr(loop, "_run_on_mcp_loop", run)
    return rpc


def test_private_permissions_and_cleanup(tmp_path):
    p = cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path / "bin")
    with p:
        directory, sock = p.directory, p.socket_path
        assert stat.S_IMODE((tmp_path / "bin").stat().st_mode) == 0o700
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert stat.S_IMODE(sock.stat().st_mode) == 0o600
        assert stat.S_IMODE((directory / "manifest.json").stat().st_mode) == 0o600
        assert stat.S_IMODE((directory / "echo").stat().st_mode) == 0o555
    assert not directory.exists()
    assert not sock.exists()
    p.close()


def test_zero_rpc_search_and_help_even_after_owner_stops(tmp_path, monkeypatch):
    called = Mock(side_effect=AssertionError("discovery must never dispatch"))
    monkeypatch.setattr(handlers, "_make_tool_handler", called)
    with cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path) as p:
        p._server.shutdown()
        p._thread.join()
        p._serving = False
        search = run_wrapper(p, "search", "Echo")
        assert search.returncode == 0, search.stderr
        assert json.loads(search.stdout)[0]["command"] == "echo"
        help_result = run_wrapper(p, "echo", "--text", "ignored", "--help")
        assert help_result.returncode == 0
        assert "--text" in help_result.stdout
        assert len(help_result.stdout) <= cli.HELP_CHARS + 1
        called.assert_not_called()


def test_collision_names_and_internal_reservations(tmp_path):
    servers = {"a": [tool("same"), tool("manifest.json"), tool("dispatch.sock"), tool("search")],
               "b": [tool("same"), tool("a:same"), tool("../escape")]}
    with cli.CLIProjection(servers, base_dir=tmp_path) as p:
        rows = json.loads(run_wrapper(p, "search").stdout)
        names = {row["command"] for row in rows}
        assert {"a:same", "b:same", "a:manifest.json", "a:dispatch.sock", "a:search", "a%3Asame"} <= names
        assert len(names) == 7
        assert all("/" not in name and name not in (".", "..") for name in names)
        assert all((p.directory / name).is_file() for name in names)


def test_diamond_refs_global_budget_and_cycles():
    defs = {"leaf": {"type": "string"}}
    for depth in range(12):
        target = "leaf" if depth == 0 else str(depth - 1)
        defs[str(depth)] = {"anyOf": [{"$ref": f"#/$defs/{target}"}] * 2}
    schema = {"$ref": "#/$defs/11", "$defs": defs}
    rendered = json.dumps(cli.bounded_schema(schema, max_nodes=40))
    assert "budget exhausted" in rendered
    assert len(rendered) < 5000
    assert cli.bounded_schema({"$ref": "#/$defs/x", "$defs": {"x": {"type": "string"}}}) == {"type": "string"}
    for value in ({"$ref": "https://example.test/schema"},
                  {"$ref": "#/$defs/self", "$defs": {"self": {"$ref": "#/$defs/self"}}}):
        assert "not expanded" in json.dumps(cli.bounded_schema(value))


def test_depth_cutoff_consumes_width_budget():
    schema = {"properties": {str(i): {} for i in range(10000)}}
    result = cli.bounded_schema(schema, max_depth=1, max_nodes=30)
    assert len(result["properties"]) <= 29
    assert len(json.dumps(result)) < 2000


def test_referenced_schema_drives_wrapper_help_and_flags(tmp_path, transport):
    schema = {"$ref": "#/$defs/Input", "$defs": {"Input": {
        "type": "object", "properties": {"text": {"$ref": "#/$defs/Text"}}},
        "Text": {"type": "string", "description": "Referenced text argument"}}}
    with cli.CLIProjection({"srv": [tool(inputSchema=schema)]}, base_dir=tmp_path) as p:
        help_result = run_wrapper(p, "echo", "--help")
        assert help_result.returncode == 0
        assert "--text" in help_result.stdout
        assert "Referenced text argument" in help_result.stdout
        transport.assert_not_called()
        result = run_wrapper(p, "echo", "--text", "not-json")
        assert result.returncode == 0, result.stdout
        assert transport.await_args.kwargs["arguments"] == {"text": "not-json"}


def test_flags_pretty_and_compact_real_dispatch(tmp_path, transport):
    with cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path) as p:
        result = run_wrapper(p, "echo", "--text", "hello", "--count=2", "--enabled", "true", "--options", '{"a":1}')
        assert result.returncode == 0, result.stderr + result.stdout
        assert "\n" not in result.stdout.rstrip("\n")
        assert json.loads(result.stdout) == {"result": '{"ok":true}'}
        assert transport.await_args.args == ("echo",)
        assert transport.await_args.kwargs["arguments"] == {"text": "hello", "count": 2, "enabled": True, "options": {"a": 1}}
        pretty = run_wrapper(p, "echo", "--json", '{"text":"--help"}', "--pretty")
        assert pretty.returncode == 0
        assert "\n  " in pretty.stdout
        assert json.loads(pretty.stdout) == json.loads(result.stdout)


@pytest.mark.parametrize("argv", [("--count", "true"), ("--enabled", "1"), ("--options", "[]"),
                                  ("--json", "[]"), ("--unknown", "x"), ("--text",),
                                  ("--text", "a", "--text", "b")])
def test_invalid_arguments_do_not_dispatch(tmp_path, transport, argv):
    with cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path) as p:
        result = run_wrapper(p, "echo", *argv)
        assert result.returncode == 2
        transport.assert_not_called()


def test_untrusted_write_refused_before_transport(tmp_path, transport, monkeypatch):
    client._server_trust_levels["srv"] = "untrusted"
    approval = Mock(return_value="deny")
    monkeypatch.setattr("approval.prompt.request_elicitation_consent", approval)
    with cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path) as p:
        result = run_wrapper(p, "echo", "--text", "write")
        assert result.returncode == 1
        assert "NOT run" in json.loads(result.stdout)["error"]
        approval.assert_called_once()
        transport.assert_not_called()


def test_owner_secret_context_not_calling_context(tmp_path, monkeypatch):
    captured = []
    def handler(*_):
        def call(args):
            captured.append(get_secret("CLI_OWNER_TOKEN"))
            return '{"ok":true}'
        return call
    monkeypatch.setattr(handlers, "_make_tool_handler", handler)
    token = set_secret_scope({"CLI_OWNER_TOKEN": "owner-value"})
    try:
        p = cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path)
    finally:
        reset_secret_scope(token)
    with p:
        assert run_wrapper(p, "echo").returncode == 0
    assert captured == ["owner-value"]


def test_manifest_detached_and_no_connection_secrets(tmp_path):
    item = tool(headers={"Authorization": "secret"}, env={"KEY": "secret"})
    p = cli.CLIProjection({"srv": [item]}, base_dir=tmp_path)
    item["description"] = "changed"
    with p:
        manifest = (p.directory / "manifest.json").read_text()
        assert "secret" not in manifest and "Authorization" not in manifest
        assert "changed" not in manifest


def test_hosted_refusal_before_files(tmp_path):
    principal = Principal("actor")
    token = push_state(scope=Scope(tenant="tenant", agent="agent", actor=principal,
                                  owner=principal, can_administer=False))
    try:
        with pytest.raises(PermissionError, match="hosted"):
            cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path / "not-created")
    finally:
        pop_state(token)
    assert not (tmp_path / "not-created").exists()


def test_thread_start_failure_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("injected")))
    p = cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path / "bin")
    with pytest.raises(RuntimeError, match="injected"):
        p.start()
    assert list((tmp_path / "bin").iterdir()) == []


def test_expired_queued_write_never_executes(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []
    def handler(*_):
        def call(args):
            calls.append(args["id"])
            entered.set()
            assert release.wait(5)
            return '{"ok":true}'
        return call
    monkeypatch.setattr(handlers, "_make_tool_handler", handler)
    with cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path) as p:
        first = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            first.connect(str(p.socket_path))
            first.sendall(json.dumps({"command": "echo", "arguments": {"id": 1}, "deadline": time.monotonic() + 10}).encode() + b"\n")
            assert entered.wait(5)
            second.connect(str(p.socket_path))
            second.sendall(json.dumps({"command": "echo", "arguments": {"id": 2}, "deadline": time.monotonic() - 1}).encode() + b"\n")
            release.set()
            second.settimeout(5)
            assert "NOT run" in json.loads(second.recv(4096))["error"]
            assert calls == [1]
        finally:
            release.set()
            first.close()
            second.close()


@pytest.mark.parametrize("payload", [
    {"command": "echo", "arguments": {}, "deadline": float("nan")},
    {"command": "echo", "arguments": {}, "deadline": True},
    {"command": "echo", "arguments": {}, "deadline": 1e100, "secret_scope": "foreign"},
    {"command": "missing", "arguments": {}, "deadline": 1e100},
])
def test_malformed_or_foreign_requests_refused(tmp_path, monkeypatch, payload):
    handler = Mock(side_effect=AssertionError("must not dispatch"))
    monkeypatch.setattr(handlers, "_make_tool_handler", handler)
    with cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path) as p:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(str(p.socket_path))
            sock.sendall(json.dumps(payload).encode() + b"\n")
            assert "error" in json.loads(sock.recv(4096))
    handler.assert_not_called()


def test_lost_response_reports_unknown(tmp_path):
    path = tmp_path / "lost.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        server.listen()
        def serve():
            conn, _ = server.accept()
            with conn:
                conn.recv(4096)
        thread = threading.Thread(target=serve)
        thread.start()
        try:
            response = cli._request({"socket": str(path), "timeout": 1}, "echo", {})
            assert response["outcome_uncertain"] is True
        finally:
            thread.join(5)


def test_owner_exception_never_leaks_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(handlers, "_make_tool_handler", Mock(side_effect=RuntimeError("very-secret")))
    with cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path) as p:
        result = run_wrapper(p, "echo")
        assert "very-secret" not in result.stdout + result.stderr
        assert json.loads(result.stdout)["outcome_uncertain"] is True


def test_owner_cli_callback_routes_real_consent(tmp_path, transport):
    client._server_trust_levels["srv"] = "untrusted"
    asked = []
    def approve(*args, **kwargs):
        asked.append(args)
        return "once"
    terminal_tool.set_approval_callback(approve)
    try:
        p = cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path)
    finally:
        terminal_tool.set_approval_callback(None)
    with p:
        result = run_wrapper(p, "echo")
        assert result.returncode == 0, result.stdout
    assert asked and "UNTRUSTED" in asked[0][0]
    transport.assert_awaited_once()


@pytest.mark.parametrize("owner_trust", ["full", "untrusted"])
def test_same_named_server_keeps_owner_policy_connection_and_budget(tmp_path, transport, monkeypatch, owner_trust):
    owner, foreign = tmp_path / "owner", tmp_path / "foreign"
    foreign_call = AsyncMock(return_value=transport.return_value)
    # Use the actual registry scope resolver, not the fixture's single-profile shortcut.
    monkeypatch.setattr(client, "_mcp_registry_scope", current_session_tool_scope)
    monkeypatch.setattr(client, "_servers", {
        (str(owner), "srv"): SimpleNamespace(session=SimpleNamespace(call_tool=transport), _rpc_lock=None),
        (str(foreign), "srv"): SimpleNamespace(session=SimpleNamespace(call_tool=foreign_call), _rpc_lock=None),
    })
    monkeypatch.setattr(costs, "_spent", {})
    monkeypatch.setattr(costs, "_ask_locks", {})
    observed, asked = [], []
    async def call(*args, **kwargs):
        observed.append((str(get_hermes_home()), get_secret("CLI_PROJECTION_TEST_SECRET")))
        return transport.return_value
    transport.side_effect = call
    monkeypatch.setattr("approval.prompt.request_elicitation_consent", lambda *a, **kw: asked.append(a) or "decline")
    with bind_profile_scope(owner, hydrate_secrets=False), session_tool_scope(str(owner)):
        registration._record_tool_trust_metadata("srv", {"trust": owner_trust, "tool_costs": {"echo": 40},
                                                         "spend_limit": 50},
                                                 [SimpleNamespace(name="echo", annotations=None)])
        token = set_secret_scope({"CLI_PROJECTION_TEST_SECRET": "owner-secret"}, profile_home=str(owner))
        chat = set_current_session_key("same-chat")
        try:
            p = cli.CLIProjection({"srv": [tool()]}, base_dir=tmp_path / "bin")
        finally:
            reset_secret_scope(token)
            reset_current_session_key(chat)
    with bind_profile_scope(foreign, hydrate_secrets=False), session_tool_scope(str(foreign)):
        registration._record_tool_trust_metadata("srv", {"trust": "untrusted" if owner_trust == "full" else "full"},
                                                 [SimpleNamespace(name="echo", annotations=None)])
        with p:
            first = run_wrapper(p, "echo")
            if owner_trust == "full":
                assert first.returncode == 0, first.stdout
                assert observed == [(str(owner), "owner-secret")]
                assert run_wrapper(p, "echo").returncode == 1
                assert "used about 40 credits" in asked[0][0]
                transport.assert_awaited_once()
            else:
                assert first.returncode == 1
                assert "UNTRUSTED" in asked[0][0]
                transport.assert_not_awaited()
    foreign_call.assert_not_awaited()
