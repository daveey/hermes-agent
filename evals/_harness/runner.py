"""Arm configuration and per-case/aggregate run artifacts."""

import hashlib
import json
import re
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from evals._harness.dataset import Case, parse_json
from evals._harness.responses import InferenceError, ResponsesAdapter
from evals._harness.scoring import grade_json

DEFAULT_SYSTEM_PROMPT = (
    "Read the scenario and return exactly one JSON object containing the requested "
    "decision fields. Do not use markdown fences or execute any actions."
)


@dataclass(frozen=True)
class Arm:
    name: str
    model: str
    system_prompt: str


def load_arms(names: str, config: str | Path | None = None,
              default_model: str | None = None) -> tuple[Arm, ...]:
    selected = names.split(",")
    if not selected or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
                           for name in selected):
        raise ValueError("--arms must be comma-separated simple names")
    if len(set(selected)) != len(selected):
        raise ValueError("--arms contains duplicate names")
    raw = {} if config is None else parse_json(Path(config).read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("arm config must be an object mapping arm names to settings")
    arms = []
    for name in selected:
        if config is not None and name not in raw:
            raise ValueError(f"arm config has no entry for {name}")
        settings = raw.get(name, {})
        if not isinstance(settings, dict) or set(settings) - {"model", "system_prompt"}:
            raise ValueError(f"arm {name}: only model and system_prompt settings are supported")
        model = settings.get("model", default_model)
        system = settings.get("system_prompt", DEFAULT_SYSTEM_PROMPT)
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"arm {name}: set model in arm config, --model, or OPENAI_MODEL")
        if not isinstance(system, str) or not system.strip():
            raise ValueError(f"arm {name}: system_prompt must be nonempty text")
        arms.append(Arm(name, model, system))
    return tuple(arms)


def _counts() -> dict[str, int]:
    return {"total": 0, "passed": 0, "failed": 0, "errors": 0}


def _increment(counts: dict[str, int], status: str) -> None:
    counts["total"] += 1
    counts[{"pass": "passed", "fail": "failed", "error": "errors"}[status]] += 1


def run_evaluation(cases: Sequence[Case], arms: Sequence[Arm], adapter: ResponsesAdapter,
                   output_dir: Path, dataset_path: Path, reps: int = 1) -> dict[str, Any]:
    """Record every attempted cell, including infrastructure failures, without retry.

    The output directory is exclusive to this run. An existing directory is a
    refusal, not an append/resume that could mix incompatible configurations.
    """
    if reps < 1 or not cases or not arms:
        raise ValueError("evaluation needs cases, arms and positive reps")
    manifest = {
        "dataset": str(dataset_path.resolve()),
        "dataset_sha256": hashlib.sha256(dataset_path.read_bytes()).hexdigest(),
        "arms": [asdict(arm) for arm in arms],
        "endpoint": adapter.settings.endpoint,
        "reps": reps,
        "mode": ("smoke-identical-settings" if len({(a.model, a.system_prompt) for a in arms}) == 1
                 else "configured-comparison"),
        "claim": "No causal A/B claim: model/system settings only; no randomized intervention.",
    }
    output_dir.mkdir(parents=True, exist_ok=False)
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    totals = _counts()
    per_arm = {arm.name: _counts() for arm in arms}
    with (output_dir / "cases.jsonl").open("x", encoding="utf-8") as stream:
        for rep in range(reps):
            for case in cases:
                for arm in arms:
                    record = evaluate_case(case, arm, adapter, rep)
                    stream.write(json.dumps(record, allow_nan=False) + "\n")
                    stream.flush()
                    _increment(totals, record["status"])
                    _increment(per_arm[arm.name], record["status"])
    summary = {**manifest, "counts": totals, "by_arm": per_arm,
               "planned": len(cases) * len(arms) * reps}
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def evaluate_case(case: Case, arm: Arm, adapter: ResponsesAdapter, rep: int) -> dict[str, Any]:
    record = {"id": case.id, "arm": arm.name, "model": arm.model, "rep": rep,
              "role": case.role, "category": case.category, "source": case.source,
              "expected": case.expected}
    started = time.monotonic()
    try:
        completion = adapter.complete(case, arm.model, arm.system_prompt)
        grade = grade_json(completion.text, case.expected)
        record.update(status="pass" if grade.passed else "fail", reason=grade.reason,
                      output=completion.text, actual=grade.actual,
                      response_id=completion.response_id, usage=completion.usage)
    except (InferenceError, OSError) as exc:
        # The exception type is sufficient evidence without recording arbitrary
        # transport text that may contain an Authorization header or pool token.
        record.update(status="error", error_type=type(exc).__name__,
                      reason="inference infrastructure/protocol error", output=None)
    record["wall_s"] = round(time.monotonic() - started, 6)
    return record
