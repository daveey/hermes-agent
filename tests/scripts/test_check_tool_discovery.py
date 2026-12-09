"""scripts/check_tool_discovery.py: the listed tool modules and the modules that register a tool must agree."""

import subprocess
from pathlib import Path

import pytest

from scripts.check_tool_discovery import discovery_problems

_REGISTERS = (
    "from tools.registry import registry\n"
    "registry.register(name='x', toolset='x', schema={}, handler=lambda *_a, **_k: '{}')\n"
)
_LIBRARY = "def helper():\n    return 1\n"


def _tracked_tools(tmp_path: Path, files: dict[str, str]) -> Path:
    tools_dir = tmp_path / "tools"
    for rel, text in files.items():
        (tools_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (tools_dir / rel).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, timeout=60)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, timeout=60)
    return tools_dir


def test_flat_modules_and_package_tool_py_that_are_listed_pass(tmp_path):
    tools_dir = _tracked_tools(tmp_path, {
        "__init__.py": "", "flat_tool.py": _REGISTERS, "helpers.py": _LIBRARY,
        "pkg/__init__.py": "", "pkg/tool.py": _REGISTERS, "pkg/helpers.py": _LIBRARY,
    })
    assert discovery_problems(tools_dir, ["tools.flat_tool", "tools.pkg.tool"]) == []


@pytest.mark.parametrize("files, listed, problem", [
    ({"new_tool.py": _REGISTERS}, [], "tools.new_tool: registers a tool at import but is not in"),
    ({"pkg/__init__.py": "", "pkg/tool.py": _REGISTERS, "pkg/extra.py": _REGISTERS}, ["tools.pkg.tool"],
     "tools.pkg.extra: registers a tool at import but is not in"),
    ({"helpers.py": _LIBRARY}, ["tools.helpers"], "tools.helpers: listed in tools.registry._TOOL_MODULES but registers no tool"),
    ({}, ["tools.gone_tool"], "tools.gone_tool: listed in tools.registry._TOOL_MODULES but registers no tool"),
    ({"pkg/__init__.py": "", "pkg/extra.py": _REGISTERS}, ["tools.pkg.extra"],
     "tools.pkg.extra: a tool in a package registers from <pkg>/tool.py"),
    ({"pkg/tool.py": _REGISTERS}, ["tools.pkg.tool"], "tools.pkg.tool: its package has no __init__.py"),
])
def test_a_difference_between_the_list_and_the_registering_modules_is_reported(tmp_path, files, listed, problem):
    tools_dir = _tracked_tools(tmp_path, {"__init__.py": "", **files})
    problems = discovery_problems(tools_dir, listed)
    assert len(problems) == 1 and problems[0].startswith(problem), problems

@pytest.mark.parametrize("shape", ["dict", "builder", "fstring", "named", "concat"])
def test_schema_preflight_catches_clipped_catalog_and_missing_tool_names(tmp_path, shape):
    import json
    from scripts.check_tool_discovery import schema_problems

    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "toolsets.py").write_text("_HERMES_CORE_TOOLS = ['terminal', 'video_analyze']")
    desc = "word " * 20 + "."
    forms = {
        "dict": f"SCHEMA = {{'name': 'terminal', 'description': {desc!r}, 'parameters': {{}}}}",
        "builder": f"SCHEMA = _schema('terminal', {desc!r}, {{}}, [])",
        "named": f"DESC = {desc[:55]!r}\nSCHEMA = {{'name': 'terminal', 'description': DESC + DESC, 'parameters': {{}}}}",
        "concat": f"SCHEMA = {{'name': 'terminal', 'description': {desc!r} + suffix, 'parameters': {{}}}}",
        "fstring": f"SCHEMA = {{'name': 'terminal', 'description': f'{desc} {{suffix}}', 'parameters': {{}}}}",
    }
    (tools / "tool.py").write_text(forms[shape], encoding="utf-8")
    for version in (3, 4):
        schema = {"$defs": {"tool_unavailable_counter": {"properties": {"dimensions": {
            "properties": {"tool_name": {"enum": []}}}}}}}
        (tmp_path / f"hermes.shared_metrics.v{version}.schema.json").write_text(json.dumps(schema))
    problems = schema_problems(tools, tmp_path)
    assert sum("catalog first sentence" in p for p in problems) == 1
    assert sum("tool_unavailable_counter missing terminal" in p for p in problems) == 2
    assert sum("tool_unavailable_counter missing video_analyze" in p for p in problems) == 2
    for desc in ("Short first. " + "long " * 30, "x" * 79 + ".", "e.g. " + "x" * 76):
        (tools / "tool.py").write_text(f"SCHEMA = {{'name': 'terminal', 'description': {desc!r}, 'parameters': {{}}}}")
        assert any("catalog" in p for p in schema_problems(tools, tmp_path)) == (len(desc) == 81)
