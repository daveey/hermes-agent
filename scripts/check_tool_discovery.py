#!/usr/bin/env python3
"""Fail when the list of built-in tool modules and the modules that register a tool differ.

Discovery imports exactly ``tools.registry._TOOL_MODULES``. A tracked module under ``tools/`` that
calls ``registry.register()`` at import and is not listed never loads, and its tools are missing with
no error. A listed module must exist and register a tool; inside a package it is ``<pkg>/tool.py``,
and the package has an ``__init__.py`` (setuptools drops a folder without one from the wheel).
The list is read from the text of ``tools/registry.py``, so the guard imports no application code.

Usage: python3 scripts/check_tool_discovery.py
"""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT))
from hermes_agent.compat.paths import current_path


def _is_registry_register_call(node: ast.AST) -> bool:
    """True when *node* is a ``registry.register(...)`` call expression."""
    if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
        return False
    func = node.value.func
    return (
        isinstance(func, ast.Attribute) and func.attr == "register"
        and isinstance(func.value, ast.Name) and func.value.id == "registry")


def module_registers_tools(module_path: Path) -> bool:
    """True when the module body (or a module-level ``for``) calls ``registry.register(...)``.
    Only module-body statements count, so helpers registering inside a function are skipped;
    a text prefilter avoids ``ast.parse`` for files lacking both words."""
    try:
        source = module_path.read_text(encoding="utf-8-sig")
        if "registry" not in source or "register" not in source:
            return False
        tree = ast.parse(source, filename=str(module_path))
    except (OSError, SyntaxError):
        return False
    # Table-driven modules register several tools from one loop, still at import time.
    return any(
        _is_registry_register_call(stmt)
        or (isinstance(stmt, ast.For) and any(_is_registry_register_call(s) for s in stmt.body))
        for stmt in tree.body)


def listed_tool_modules(registry_source: Path) -> tuple[str, ...]:
    """``_TOOL_MODULES`` as ``tools/registry.py`` writes it."""
    for node in ast.parse(registry_source.read_text(encoding="utf-8-sig")).body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "_TOOL_MODULES" and node.value:
            return tuple(ast.literal_eval(node.value))
    raise SystemExit(f"check_tool_discovery: {registry_source} assigns no _TOOL_MODULES")


def discovery_problems(tools_dir: Path, listed: Iterable[str]) -> list[str]:
    """One line per difference between *listed* (module names under the ``tools`` package) and the
    tracked modules under *tools_dir* that register a tool at import."""
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py"],
        cwd=tools_dir, capture_output=True, text=True, check=True, timeout=60,
    ).stdout
    registering = {
        ".".join(("tools", *Path(rel).with_suffix("").parts)) for rel in tracked.split("\0")
        if rel and module_registers_tools(tools_dir / rel)
    }
    listed = list(listed)
    problems = [f"{module}: registers a tool at import but is not in tools.registry._TOOL_MODULES"
                for module in sorted(registering - set(listed))]
    for module in listed:
        parts = module.split(".")[1:]
        path = tools_dir.joinpath(*parts).with_suffix(".py")
        if len(parts) > 1 and parts[-1] != "tool":
            problems.append(f"{module}: a tool in a package registers from <pkg>/tool.py")
        elif len(parts) > 1 and not (path.parent / "__init__.py").is_file():
            problems.append(f"{module}: its package has no __init__.py, so the wheel would drop it")
        elif module not in registering:
            problems.append(f"{module}: listed in tools.registry._TOOL_MODULES but registers no tool at import")
    return problems


def _description_lead(desc: ast.AST | None, symbols: dict[str, ast.expr]) -> str:
    pending, lead = [(desc, frozenset())], []
    while pending:
        desc, seen = pending.pop()
        if id(desc) in seen:
            break
        seen = seen | {id(desc)}
        if isinstance(desc, ast.Constant) and isinstance(desc.value, str):
            lead.append(desc.value)
        elif isinstance(desc, ast.Name):
            pending.append((symbols.get(desc.id), seen))
        elif isinstance(desc, ast.BinOp) and isinstance(desc.op, ast.Add):
            pending.extend(((desc.right, seen), (desc.left, seen)))
        elif isinstance(desc, ast.JoinedStr):
            pending.extend((part, seen) for part in reversed(desc.values))
        else:  # Dynamic suffixes cannot shorten the literal first sentence.
            break
    return "".join(lead)


def schema_problems(tools_dir: Path, schema_dir: Path) -> list[str]:
    """Fast static preflight; runtime tests additionally cover computed/dynamic schemas."""
    names, descriptions = set(), []
    toolsets = tools_dir / "toolsets.py"
    if toolsets.is_file():
        for node in ast.walk(ast.parse(toolsets.read_text(encoding="utf-8-sig"))):
            value = node.value if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_HERMES_CORE_TOOLS" for t in node.targets) else None
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("_ts", "_bundle") and len(node.args) > 1:
                value = node.args[1]
            if isinstance(value, (ast.List, ast.Tuple)):
                names.update(n.value for n in value.elts if isinstance(n, ast.Constant) and isinstance(n.value, str))
    for path in tools_dir.rglob("*.py"):
        source = path.read_text(encoding="utf-8-sig")
        if "description" not in source and "_schema" not in source:
            continue
        tree = ast.parse(source)
        symbols = {t.id: n.value for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
        roots = [s for s in tree.body if isinstance(s, (ast.Assign, ast.AnnAssign)) or "schema" in getattr(s, "name", "")]
        for node in (n for root in roots for n in ast.walk(root)):
            if isinstance(node, ast.Dict):
                fields = {k.value: v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)}
                name, desc = fields.get("name"), fields.get("description")
                if "parameters" not in fields:
                    continue
            elif isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_schema" and len(node.args) >= 2:
                name, desc = node.args[:2]  # schema-builder calls, e.g. Kanban's _schema
            else:
                continue
            if not isinstance(name, ast.Constant) or not isinstance(name.value, str):
                continue
            names.add(name.value)
            descriptions.append((name.value, _description_lead(desc, symbols)))
    # Match tool_search_catalog's sentence boundaries without importing optional dependencies.
    sentence_end = re.compile(r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)[.!?](?=\s|$)")
    problems = []
    for name, desc in descriptions:
        text = " ".join(desc.split())
        match = sentence_end.search(text)
        if (match.end() if match else len(text)) > 80:
            problems.append(f"{name}: catalog first sentence exceeds 80 characters")
    if not names:  # Minimal hook fixtures have no builtin schemas.
        return problems
    for version in (3, 4):
        path = schema_dir / f"hermes.shared_metrics.v{version}.schema.json"
        schema = json.loads(path.read_text(encoding="utf-8-sig"))
        allowed = schema["$defs"]["tool_unavailable_counter"]["properties"]["dimensions"]["properties"]["tool_name"]["enum"]
        problems.extend(f"{path.name}: tool_unavailable_counter missing {name}" for name in sorted(names - set(allowed)))
    return problems


def main() -> int:
    tools_dir = ROOT / current_path("tools")
    problems = discovery_problems(tools_dir, listed_tool_modules(tools_dir / "registry.py"))
    problems += schema_problems(tools_dir, ROOT / current_path("hermes_cli") / "observability/schemas")
    if problems:
        print("Built-in tool discovery/schema problems:", file=sys.stderr)
        for line in problems:
            print(f"  {line}", file=sys.stderr)
        return 1
    print("check_tool_discovery: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
