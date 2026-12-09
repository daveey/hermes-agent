"""Strict, non-executable JSONL dataset loading and installed-name resolution."""

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home


class DatasetError(ValueError):
    """An absent or invalid dataset (always raised before inference)."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


def parse_json(text: str) -> Any:
    """Reject ambiguous duplicate keys and non-standard NaN/Infinity values."""
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
                      parse_float=_finite_float)


@dataclass(frozen=True)
class Case:
    id: str
    prompt: str
    role: str
    category: str
    source: str
    expected: dict[str, Any]


def resolve_dataset(dataset: str, dataset_dir: str | Path | None = None) -> Path:
    """Resolve a literal file or a simple installed dataset name, never a command."""
    candidate = Path(dataset).expanduser()
    if candidate.is_file():
        return candidate.resolve()
    if candidate.suffix == ".jsonl" or "/" in dataset or "\\" in dataset:
        raise DatasetError(f"dataset file not found: {dataset}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", dataset):
        raise DatasetError("dataset name must be a simple name or an explicit JSONL path")
    home = get_hermes_home()
    directories = [Path(dataset_dir).expanduser()] if dataset_dir is not None else [
        home / "evals" / "datasets",
        home / "repos" / "hermes-state" / "home" / "evals" / "datasets",
    ]
    for directory in directories:
        path = directory / f"{dataset}.jsonl"
        if path.is_file():
            return path.resolve()
    searched = ", ".join(str(directory / f"{dataset}.jsonl") for directory in directories)
    raise DatasetError(f"dataset not found; searched: {searched}; use --dataset-dir or a file path")


def load_dataset(path: str | Path) -> tuple[Case, ...]:
    """Require the complete shared schema, unique IDs, and at least one case."""
    path = Path(path)
    cases = []
    ids = set()
    fields = {"id", "prompt", "role", "category", "source", "expected"}
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    row = parse_json(line)
                    if not isinstance(row, dict) or set(row) != fields:
                        raise ValueError(f"each case requires exactly {', '.join(sorted(fields))}")
                    for key in fields - {"expected"}:
                        if not isinstance(row[key], str) or not row[key].strip():
                            raise ValueError(f"{key} must be a nonempty string")
                    if not isinstance(row["expected"], dict) or not row["expected"]:
                        raise ValueError("expected must be a nonempty JSON object")
                    if row["id"] in ids:
                        raise ValueError(f"duplicate case id: {row['id']}")
                    cases.append(Case(**row))
                    ids.add(row["id"])
                except (ValueError, RecursionError) as exc:
                    raise DatasetError(f"{path}:{line_number}: {exc}") from exc
    except (OSError, UnicodeError) as exc:
        raise DatasetError(f"cannot read dataset {path}: {exc}") from exc
    if not cases:
        raise DatasetError(f"dataset is empty: {path}")
    return tuple(cases)
