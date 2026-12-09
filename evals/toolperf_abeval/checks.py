"""Small declarative scorer for the historical toolperf traps (never executes data)."""

from pathlib import Path
from typing import Any


def _sandbox_file(work: Path, relative: str) -> Path:
    if not isinstance(relative, str):
        raise ValueError("check path must be text")
    path = (work / relative).resolve()
    if not path.is_relative_to(work.resolve()):
        raise ValueError("check path escapes sandbox")
    return path


def _check(spec: dict[str, Any], text: str, work: Path) -> bool:
    kind = spec.get("kind")
    value = spec.get("value")
    if not isinstance(value, str):
        raise ValueError("check value must be text")
    if kind == "text_contains":
        if set(spec) - {"kind", "value", "remove_commas"}:
            raise ValueError("unsupported text check setting")
        if spec.get("remove_commas", False):
            text = text.replace(",", "")
        return value in text
    if kind not in {"file_contains", "file_count"}:
        raise ValueError(f"unsupported check kind: {kind}")
    if set(spec) - {"kind", "path", "value", "count"}:
        raise ValueError("unsupported file check setting")
    relative = spec.get("path")
    if not isinstance(relative, str):
        raise ValueError("check path must be text")
    path = _sandbox_file(work, relative)
    if not path.exists():
        return False
    content = path.read_text(encoding="utf-8-sig")
    return (content.count(value) == spec.get("count") if kind == "file_count"
            else value in content)


def check_success(expected: dict[str, Any], text: str, work: Path) -> bool:
    """All checks must pass, preserving original substring/BOM/count semantics.

    This scorer is intentionally separate from the shared JSON decision scorer.
    Missing/unreadable files are failures in the historical report, not shell
    hooks or import strings supplied by the dataset.
    """
    if set(expected) != {"checks"} or not isinstance(expected["checks"], list) or not expected["checks"]:
        raise ValueError("toolperf expected must contain a nonempty checks list")
    if not all(isinstance(spec, dict) for spec in expected["checks"]):
        raise ValueError("each toolperf check must be an object")
    return all(_check(spec, text, work) for spec in expected["checks"])
