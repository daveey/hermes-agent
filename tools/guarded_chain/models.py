"""Validate the entire bounded recipe before any command runs."""

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Guard:
    exit_code: int = 0
    stdout_regex: str | None = None
    stderr_not_regex: str | None = None
    file_exists: str | None = None
    non_empty_diff: bool = False


@dataclass(frozen=True)
class Step:
    name: str
    command: str
    cwd: str | None
    timeout_s: int
    guard: Guard


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise ValueError(f"{field} must be a nonempty string of at most {limit} characters without NUL")
    return value


def _integer(value: Any, field: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field} must be an integer from {low} to {high}")
    return value


def _guard(raw: Any) -> Guard:
    if not isinstance(raw, dict) or raw.keys() - Guard.__dataclass_fields__.keys():
        raise ValueError("guard must be an object containing only supported guards")
    code = _integer(raw.get("exit_code", 0), "exit_code", 0, 255)
    values = {}
    for key in ("stdout_regex", "stderr_not_regex", "file_exists"):
        if key in raw:
            values[key] = _text(raw[key], key, 1024)
            if key.endswith("regex"):
                re.compile(values[key])
    diff = raw.get("non_empty_diff", False)
    if type(diff) is not bool:
        raise ValueError("non_empty_diff must be a boolean")
    return Guard(exit_code=code, non_empty_diff=diff, **values)


def parse_steps(raw: Any) -> tuple[Step, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 20:
        raise ValueError("steps must contain 1 to 20 steps")
    steps = []
    for item in raw:
        if not isinstance(item, dict) or item.keys() - {"name", "command", "cwd", "timeout_s", "guard"}:
            raise ValueError("each step must be an object containing only supported step fields")
        steps.append(Step(
            name=_text(item.get("name"), "name", 128),
            command=_text(item.get("command"), "command", 32_000),
            cwd=_text(item["cwd"], "cwd", 4096) if "cwd" in item else None,
            timeout_s=_integer(item.get("timeout_s", 180), "timeout_s", 1, 600),
            guard=_guard(item.get("guard", {})),
        ))
    if sum(step.timeout_s for step in steps) > 1800:
        raise ValueError("total step timeouts must not exceed 1800 seconds")
    return tuple(steps)
