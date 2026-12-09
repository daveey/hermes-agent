"""CLI for installed/private JSON decision datasets using an explicit pool URL."""

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from evals._harness.dataset import load_dataset, resolve_dataset
from evals._harness.responses import OpenAISettings, ResponsesAdapter
from evals._harness.runner import load_arms, run_evaluation


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, help="JSONL path or installed name (e.g. kanban-v1)")
    parser.add_argument("--dataset-dir", type=Path, help="override installed dataset directory (no fallback)")
    parser.add_argument("--arms", default="a,b", help="comma-separated arm names (default: a,b)")
    parser.add_argument("--arm-config", "--arms-config", type=Path,
                        help="JSON object mapping arm names to model/system_prompt")
    parser.add_argument("--model", help="default model; otherwise OPENAI_MODEL (no implicit paid model)")
    parser.add_argument("--openai-base-url", "--base-url", help="pool base URL; otherwise OPENAI_BASE_URL")
    parser.add_argument("--openai-api-key", "--api-key", help="pool token; prefer OPENAI_API_KEY")
    parser.add_argument("--timeout", type=float, default=120.0, help="HTTP timeout seconds")
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--output-dir", type=Path, help="new exclusive run directory")
    return parser


def main(argv: list[str] | None = None, *, call=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        path = resolve_dataset(args.dataset, args.dataset_dir)
        cases = load_dataset(path)
        arms = load_arms(args.arms, args.arm_config, args.model or os.environ.get("OPENAI_MODEL"))
        if args.reps < 1:
            raise ValueError("--reps must be positive")
        base_url = args.openai_base_url or os.environ.get("OPENAI_BASE_URL")
        api_key = args.openai_api_key or os.environ.get("OPENAI_API_KEY")
        if not base_url or not api_key:
            raise ValueError("set explicit --openai-base-url/OPENAI_BASE_URL and OPENAI_API_KEY (no fallback)")
        settings = OpenAISettings(base_url, api_key, args.timeout)
        adapter = ResponsesAdapter(settings) if call is None else ResponsesAdapter(settings, call=call)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        output = args.output_dir or Path("eval-results") / f"{stamp}-{uuid4().hex[:8]}"
        summary = run_evaluation(cases, arms, adapter, output, path, args.reps)
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps({"output_dir": str(output), **summary}, indent=2))
    # A failure remains visible in artifacts; infra errors are never exclusions.
    return 2 if summary["counts"]["errors"] else (1 if summary["counts"]["failed"] else 0)
