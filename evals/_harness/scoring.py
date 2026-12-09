"""Deterministic decision grading: expected fields are an exact JSON subset."""

from dataclasses import dataclass
from typing import Any

from evals._harness.dataset import parse_json


@dataclass(frozen=True)
class Grade:
    passed: bool
    reason: str
    actual: Any = None


def _json_equal(actual: Any, expected: Any) -> bool:
    # Python considers True == 1. JSON decisions must not confuse those types.
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(actual) is type(expected) and actual == expected
    if isinstance(expected, dict):
        return isinstance(actual, dict) and actual.keys() == expected.keys() and all(
            _json_equal(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            _json_equal(a, e) for a, e in zip(actual, expected)
        )
    return actual == expected


def grade_json(output: str, expected: dict[str, Any]) -> Grade:
    """No markdown stripping, fuzzy matching, shell commands, or judge model.

    Extra top-level output keys (e.g. rationale) are allowed. A selected field's
    entire value must match: nested objects and arrays are not partial matches.
    """
    try:
        actual = parse_json(output)
    except (ValueError, RecursionError) as exc:
        return Grade(False, f"invalid JSON: {exc}")
    if not isinstance(actual, dict):
        return Grade(False, "output must be a JSON object", actual)
    mismatched = [key for key, value in expected.items()
                  if key not in actual or not _json_equal(actual[key], value)]
    if mismatched:
        return Grade(False, f"expected fields differ: {', '.join(sorted(mismatched))}", actual)
    return Grade(True, "expected fields matched exactly", actual)
