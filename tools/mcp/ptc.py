"""Cell-bound programmatic MCP discovery and calls; no model tool registration.

The catalog is a local snapshot. Calls resolve only its exact identities and use
normal registry dispatch, including hosted refusal, argument checks and MCP gates.
"""
from __future__ import annotations

import json
import socketserver
import time

from tools.mcp.cli_projection import CLIProjection, _Dispatch, _catalog
from tools.registry import registry, tool_error
from tools.calls import handle_function_call
from tools.code_execution_rpc import _handle_rpc_request

BRIDGE_TOOLS = frozenset({"mcp_search", "mcp_call"})


class MCPBridge:
    """Immutable discovery snapshot and a shared cell RPC/CLI admission lock."""

    def __init__(self, catalog):
        self.catalog = catalog
        self.rows = _catalog(catalog)
        self.names = {(server, tool["name"]): tool["registry_name"]
                      for server, tools in catalog.items() for tool in tools}


    def dispatch(self, name, args, **identity):
        if name == "mcp_search":
            query = args.get("query", "")
            if not isinstance(query, str):
                return tool_error("mcp_search query must be a string")
            return json.dumps({"tools": [row for row in self.rows if query.casefold() in
                                         (row["server"] + " " + row["command"] + " " + row["description"]).casefold()]})
        server, tool = args.get("server"), args.get("tool")
        arguments = args.get("arguments", {})
        if not isinstance(server, str) or not isinstance(tool, str) or not isinstance(arguments, dict):
            return tool_error("mcp_call requires server, tool and an arguments object")
        target = self.names.get((server, tool))
        if target is None:
            return tool_error("MCP tool is not available in this execute_code cell")
        # Recheck exact provenance: a reconnect can replace a normalized name.
        entry = registry.get_entry(target)
        if entry is None or entry.source_identity != (server, tool):
            return tool_error("MCP tool identity changed; rediscover before calling")
        result = handle_function_call(target, arguments, expected_source_identity=(server, tool), **identity)
        return result if isinstance(result, str) else json.dumps(result)


class _CellDispatch(socketserver.ThreadingMixIn, _Dispatch):
    # Handler/approval completion must never defeat a cell timeout. Retired
    # authority refuses queued calls; in-flight outcomes are not replayed.
    daemon_threads = True
    block_on_close = False


class CellProjection(CLIProjection):
    """CLI calls spend the SAME cell budget and retire with the cell's authority."""

    _dispatch_type = _CellDispatch

    def __init__(self, bridge, authority, kernel, max_tool_calls, *, tool_timeout=60):
        super().__init__(bridge.catalog, tool_timeout=tool_timeout)
        self._authority = authority
        self._kernel = kernel
        self._max_tool_calls = max_tool_calls
        self._bridge = bridge

    def _execute(self, command, arguments, *, deadline=None, cell_token=""):
        row = self._commands.get(command) if isinstance(command, str) else None
        if row is None or not isinstance(arguments, dict):
            return {"error": "Unknown MCP command or invalid arguments"}
        with self._kernel.rpc_request_lock:
            if not self._authority.active or cell_token != self._authority.mcp_cell:
                return {"error": "MCP CLI belongs to a retired execute_code cell"}
            # The threaded socket handler may have waited behind another helper
            # or CLI call. Expiry must be checked at actual serialized admission,
            # before dispatch (which spends budget and invokes policy/handlers).
            if deadline is not None and time.monotonic() >= deadline:
                return {"error": "MCP request expired before admission; tool was NOT run"}
            raw = _handle_rpc_request(
                {"tool": "mcp_call", "args": {"server": row["server"], "tool": row["tool"],
                                               "_mcp_cell": cell_token,
                                               "arguments": arguments}},
                allowed_tools=BRIDGE_TOOLS, tool_call_counter=self._kernel.tool_call_counter,
                max_tool_calls=self._max_tool_calls, dispatch=self._authority.dispatch,
                tool_call_log=self._kernel.tool_call_log, call_start=time.monotonic(), where="MCP CLI")
        return json.loads(raw) if isinstance(raw, str) else raw
