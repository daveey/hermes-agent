"""Session-owned, local MCP command projection.

Discovery uses only the caller's already-discovered tool dictionaries. A projection
is explicitly started/closed by its owner; this module does not wire PATH or agent
lifecycle. Wrappers contain no credentials and never connect for search or help.
Execution crosses a private UDS back to the captured owner context and the normal
MCP handler, retaining its secret, trust, admission and cost checks.
"""
from __future__ import annotations

import contextvars
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import time
from collections import Counter
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from hermes_constants import get_hermes_home, socket_safe_tmpdir
from hermes_scope import current_scope
from hermes_cli._startup_fast import project_root_str
from tools.context import capture_thread_callbacks
from tools.mcp import handlers

SCHEMA_NODES = 256
SCHEMA_DEPTH = 12
HELP_CHARS = 16000
REQUEST_BYTES = 1024 * 1024
RESPONSE_BYTES = 4 * 1024 * 1024
_RESERVED = frozenset({"search", "manifest.json", "dispatch.sock"})


def bounded_schema(schema: Any, *, max_nodes: int = SCHEMA_NODES,
                   max_depth: int = SCHEMA_DEPTH) -> Any:
    """Expand local JSON pointers with one global budget, not a per-branch budget.

    Depth-rejected nodes consume budget too. No remote refs, file reads or schema
    fetches are allowed; cycles and unresolved refs remain explicit markers.
    """
    remaining = max(0, min(int(max_nodes), SCHEMA_NODES))
    depth_limit = max(0, min(int(max_depth), SCHEMA_DEPTH))

    def walk(value, depth, active):
        nonlocal remaining
        if remaining <= 0:
            return "[schema budget exhausted]"
        remaining -= 1
        if depth > depth_limit:
            return "[schema depth limit]"
        if isinstance(value, dict):
            out = {}
            ref = value.get("$ref")
            if isinstance(ref, str):
                target = schema
                try:
                    if not ref.startswith("#/") or ref in active:
                        raise ValueError("nonlocal or cyclic ref")
                    for part in ref[2:].split("/"):
                        key = part.replace("~1", "/").replace("~0", "~")
                        target = target[int(key)] if isinstance(target, list) else target[key]
                    expanded = walk(target, depth + 1, active | {ref})
                except (KeyError, IndexError, TypeError, ValueError):
                    expanded = {"$ref": ref[:256], "note": "reference not expanded"}
                if all(key in ("$ref", "$defs", "definitions") for key in value):
                    return expanded
                out = dict(expanded) if isinstance(expanded, dict) else {"resolved": expanded}
            for key, child in value.items():
                if key in ("$ref", "$defs", "definitions"):
                    continue
                if remaining <= 0:
                    out["[truncated]"] = "schema budget exhausted"
                    break
                out[str(key)[:256]] = walk(child, depth + 1, active)
            return out
        if isinstance(value, list):
            out = []
            for child in value:
                if remaining <= 0:
                    out.append("[schema budget exhausted]")
                    break
                out.append(walk(child, depth + 1, active))
            return out
        if isinstance(value, str):
            return value[:1024]
        return value if value is None or type(value) in (bool, int, float) else str(value)[:1024]

    return walk(schema, 0, frozenset())


def _component(value: str) -> str:
    # Percent escapes are injective, including '%' and ':'. Never produce paths,
    # dot entries or option-looking executables. Reject names beyond NAME_MAX.
    if not isinstance(value, str) or not value:
        raise ValueError("MCP names must be nonempty strings")
    encoded = quote(value, safe="_-.")
    if encoded.startswith((".", "-")):
        encoded = "%" + format(ord(encoded[0]), "02X") + encoded[1:]
    return encoded


def _catalog(servers: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[dict]:
    rows = []
    seen = set()
    for server, tools in servers.items():
        for tool in tools:
            name = tool["name"]
            if (server, name) in seen:
                raise ValueError("Duplicate MCP server/tool identity")
            seen.add((server, name))
            rows.append({"server": server, "tool": name,
                         "description": str(tool.get("description", ""))[:4000],
                         "inputSchema": bounded_schema(tool.get("inputSchema", {}))})
    counts = Counter(row["tool"] for row in rows)
    for row in rows:
        name = _component(row["tool"])
        if counts[row["tool"]] > 1 or name in _RESERVED:
            name = _component(row["server"]) + ":" + name
        if len(name.encode()) > 240:
            raise ValueError("Projected MCP command exceeds filename budget")
        row["command"] = name
    return sorted(rows, key=lambda row: row["command"])


def _require_local():
    scope = current_scope()
    if scope is not None and not scope.is_local:
        raise PermissionError("MCP CLI projection is not available in hosted scopes")


class _Dispatch(socketserver.UnixStreamServer):
    allow_reuse_address = False

    def handle_error(self, request, client_address):
        # Never log tool arguments, exceptions containing secrets or broken pipes.
        return


class _RequestHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(2)
        try:
            raw = self.rfile.readline(REQUEST_BYTES + 2)
            if len(raw) > REQUEST_BYTES + 1 or not raw.endswith(b"\n"):
                raise ValueError("Invalid MCP request size")
            payload = json.loads(raw)
            if (not isinstance(payload, dict) or not {"command", "arguments", "deadline"} <= set(payload)
                    or set(payload) - {"command", "arguments", "deadline", "cell_token"}):
                raise ValueError("Invalid MCP request")
            deadline = payload["deadline"]
            if type(deadline) not in (int, float) or not math.isfinite(deadline):
                raise ValueError("Invalid admission deadline")
            if time.monotonic() >= deadline:
                response = {"error": "MCP request expired before admission; tool was NOT run"}
            else:
                response = self.server.projection._execute(payload["command"], payload["arguments"],
                    deadline=deadline, cell_token=payload.get("cell_token", ""))
            data = json.dumps(response, ensure_ascii=True, separators=(",", ":")).encode()
            if len(data) > RESPONSE_BYTES:
                data = json.dumps({"error": "MCP response exceeds byte limit; outcome unknown. Verify effects before retrying.",
                                   "outcome_uncertain": True}).encode()
        except (ValueError, TypeError, OSError, OverflowError):
            data = b'{"error":"Invalid MCP CLI request"}'
        self.wfile.write(data + b"\n")


class CLIProjection:
    """Private per-session wrappers and owner-context dispatch.

    ``servers`` is a snapshot of tools/list results, not connection configuration.
    The owner must close this instance when the session ends. A sequential server
    deliberately bounds concurrent work; queued calls have admission deadlines.
    """
    _dispatch_type = _Dispatch

    def __init__(self, servers: Mapping[str, Sequence[Mapping[str, Any]]], *,
                 base_dir: Path | str | None = None, tool_timeout: float = 60):
        _require_local()
        if not math.isfinite(tool_timeout) or tool_timeout <= 0:
            raise ValueError("tool_timeout must be finite and positive")
        self._context = contextvars.copy_context()
        self._callbacks = capture_thread_callbacks()
        self._rows = _catalog(servers)
        self._commands = {row["command"]: row for row in self._rows}
        self._base = Path(base_dir) if base_dir is not None else get_hermes_home() / "cache" / "mcp-bin"
        self.tool_timeout = tool_timeout
        self.directory: Path | None = None
        self.socket_path: Path | None = None
        self._socket_dir: Path | None = None
        self._server = None
        self._thread = None
        self._serving = False

    def start(self):
        if self.directory is not None:
            raise RuntimeError("MCP CLI projection already started")
        self._context.run(_require_local)
        self._base.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self._base.is_symlink() or self._base.stat().st_uid != os.getuid():  # windows-footgun: ok -- AF_UNIX/POSIX projection
            raise PermissionError("MCP CLI base must be an owned non-symlink directory")
        os.chmod(self._base, 0o700)
        self.directory = Path(tempfile.mkdtemp(prefix="session-", dir=self._base))
        try:
            self.socket_path = self.directory / "dispatch.sock"
            if len(os.fsencode(self.socket_path)) > 100:
                self._socket_dir = Path(tempfile.mkdtemp(prefix="mcp-", dir=socket_safe_tmpdir()))
                self.socket_path = self._socket_dir / "dispatch.sock"
            self._server = self._dispatch_type(str(self.socket_path), _RequestHandler)
            self._server.projection = self
            os.chmod(self.socket_path, 0o600)
            manifest = {"version": 1, "socket": str(self.socket_path),
                        "timeout": self.tool_timeout + 15, "tools": self._rows}
            self._write("manifest.json", json.dumps(manifest), 0o600)
            root = project_root_str()
            for name in ["search", *self._commands]:
                script = (f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {root!r})\n"
                          "from tools.mcp.cli_projection import wrapper_main\n"
                          f"raise SystemExit(wrapper_main({str(self.directory / 'manifest.json')!r}, {name!r}))\n")
                self._write(name, script, 0o555)
            self._thread = threading.Thread(target=self._server.serve_forever,  # health: allow HX012 -- each request binds the constructor's owner, not start()'s caller
                                            kwargs={"poll_interval": .05}, daemon=True,
                                            name="mcp-cli-dispatch")
            self._thread.start()
            self._serving = True
            return self
        except BaseException:
            self.close()
            raise

    def _write(self, name, text, mode):
        fd = os.open(self.directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)

    def _execute(self, command, arguments, *, deadline=None, cell_token=""):
        if not isinstance(command, str) or command not in self._commands or not isinstance(arguments, dict):
            return {"error": "Unknown MCP command or invalid arguments"}

        def invoke():
            _require_local()
            try:
                for setter, callback in self._callbacks:
                    setter(callback)
                row = self._commands[command]
                result = handlers._make_tool_handler(row["server"], row["tool"], self.tool_timeout)(arguments)
                return json.loads(result) if isinstance(result, str) else result
            finally:
                for setter, _callback in self._callbacks:
                    setter(None)

        try:
            return self._context.copy().run(invoke)
        except Exception:  # health: allow BLE001 -- redact arbitrary credential/transport failures at the UDS boundary
            # Handler errors are already structured/redacted. Never expose raw
            # exception text from a credential source or an unknown write outcome.
            return {"error": "MCP dispatch failed; outcome unknown. Verify effects before retrying.",
                    "outcome_uncertain": True}

    def close(self):
        if self._server is not None:
            if self._serving:
                self._server.shutdown()
                self._thread.join()
            self._server.server_close()
        if self.directory is not None:
            shutil.rmtree(self.directory)
        if self._socket_dir is not None:
            shutil.rmtree(self._socket_dir)
        self.directory = self.socket_path = self._socket_dir = None
        self._server = self._thread = None
        self._serving = False

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.close()


def _request(manifest, command, arguments, *, cell_token=""):
    data = json.dumps({"command": command, "arguments": arguments,
                       "cell_token": cell_token,
                       "deadline": time.monotonic() + manifest["timeout"]},
                      separators=(",", ":")).encode() + b"\n"
    if len(data) > REQUEST_BYTES + 1:
        raise ValueError("MCP arguments exceed byte limit")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(manifest["timeout"])
        client.connect(manifest["socket"])
        try:
            client.sendall(data)
            with client.makefile("rb") as stream:
                raw = stream.readline(RESPONSE_BYTES + 2)
        except OSError:
            return {"error": "MCP CLI response lost after submission; outcome unknown. Do not retry without verifying effects.",
                    "outcome_uncertain": True}
    if len(raw) > RESPONSE_BYTES + 1 or not raw.endswith(b"\n"):
        return {"error": "MCP CLI response incomplete; outcome unknown. Verify effects before retrying.",
                "outcome_uncertain": True}
    return json.loads(raw)


def _help(row):
    schema = row["inputSchema"]
    props = schema.get("properties", {}) if isinstance(schema, dict) else {}
    flags = " ".join("--" + key for key in props if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", key))
    return (f"{row['command']}: {row['description']}\n"
            f"Flags: {flags}\n--json OBJECT | --flag VALUE; --pretty; --help\n"
            + json.dumps(schema, ensure_ascii=True, indent=2))[:HELP_CHARS]


def _arguments(argv, row):
    args, pretty = {}, False
    schema = row["inputSchema"]
    props = schema.get("properties", {}) if isinstance(schema, dict) else {}
    index = 0
    while index < len(argv):
        token = argv[index]
        index += 1
        if token == "--pretty":
            pretty = True
            continue
        if not token.startswith("--"):
            raise ValueError("Expected --json OBJECT or --flag VALUE")
        flag, equal, value = token[2:].partition("=")
        if not equal:
            if index >= len(argv):
                raise ValueError(f"Missing value for --{flag}")
            value = argv[index]
            index += 1
        if flag == "json":
            decoded = json.loads(value)
            if not isinstance(decoded, dict):
                raise ValueError("--json requires an object")
            if args.keys() & decoded.keys():
                raise ValueError("Duplicate arguments")
            args.update(decoded)
            continue
        if flag not in props or flag in args:
            raise ValueError(f"Unknown or duplicate flag: --{flag}")
        spec = props[flag]
        kind = spec.get("type") if isinstance(spec, dict) else None
        if kind == "string":
            decoded = value
        else:
            decoded = json.loads(value)
            valid = {"integer": type(decoded) is int, "number": type(decoded) in (int, float),
                     "boolean": type(decoded) is bool, "object": isinstance(decoded, dict),
                     "array": isinstance(decoded, list), "null": decoded is None}
            if kind in valid and not valid[kind]:
                raise ValueError(f"Invalid value for --{flag}: expected {kind}")
        args[flag] = decoded
    return args, pretty


def wrapper_main(manifest_path, command, argv=None):
    """Run a generated command; discovery/help never touch the dispatch socket."""
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
        rows = manifest["tools"]
        if command == "search":
            pretty = "--pretty" in argv
            query = " ".join(arg for arg in argv if arg != "--pretty").casefold()
            result = [row for row in rows if query in
                      (row["command"] + " " + row["description"]).casefold()]
        else:
            row = next(row for row in rows if row["command"] == command)
            if "--help" in argv:
                print(_help(row))
                return 0
            arguments, pretty = _arguments(argv, row)
            result = _request(manifest, command, arguments,
                              cell_token=os.environ.get("HERMES_MCP_CELL", ""))  # health: allow HX002 -- per-process IPC provenance, never a behavioural setting
        print(json.dumps(result, ensure_ascii=True, indent=2 if pretty else None,
                         separators=None if pretty else (",", ":")))
        return int(isinstance(result, dict) and "error" in result)
    except (ValueError, TypeError, KeyError, StopIteration, OSError):
        print(json.dumps({"error": "Invalid MCP CLI arguments or unavailable projection"}))
        return 2