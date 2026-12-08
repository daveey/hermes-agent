"""Bounded V1 terminal recipe tool. Recipes never grant approval or policy authority."""

import json
import os
import re
import time
import uuid

from hermes_constants import get_hermes_home
from tools.guarded_chain.models import parse_steps
from tools.guarded_chain.runtime import ReplayStep, bind_step, current_step
from tools.registry import registry, tool_error
from tools.terminal_tool import check_terminal_requirements


SCHEMA = {
    "name": "run_guarded_chain",
    "description": "Run shell steps sequentially with per-step guards and safety checks. No model round-trips while deterministic guards pass. Every step retains terminal safety and approval checks. Stop at the first failure; return compact passed receipts and full failing output. No automatic retry or rollback.",
    "parameters": {"type": "object", "required": ["steps"], "properties": {
        "steps": {"type": "array", "minItems": 1, "maxItems": 20, "items": {
            "type": "object", "required": ["name", "command"], "properties": {
                "name": {"type": "string"}, "command": {"type": "string"},
                "cwd": {"type": "string", "description": "Per-step absolute working directory; omission inherits terminal session cwd."},
                "timeout_s": {"type": "integer", "minimum": 1, "maximum": 600, "default": 180},
                "guard": {"type": "object", "properties": {
                    "exit_code": {"type": "integer", "default": 0},
                    "stdout_regex": {"type": "string"}, "stderr_not_regex": {"type": "string"},
                    "file_exists": {"type": "string", "description": "Path relative to the step cwd (or absolute)."},
                    "non_empty_diff": {"type": "boolean", "description": "Require tracked staged/unstaged changes against HEAD in the step cwd; untracked-only changes do not count."},
                }},
            },
        }},
    }},
}


def _persist(stream, span: dict) -> None:
    stream.write(json.dumps(span, ensure_ascii=False) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def run_guarded_chain(args: dict, **ids) -> str:
    from tools.calls import handle_function_call, suppress_post_tool_call_hook  # health: allow PLC0415 -- schema discovery imports this tool while tools.calls is partially initialized
    if current_step() is not None:
        return tool_error("Nested guarded chains are not supported")
    try:
        steps = parse_steps(args.get("steps"))
    except (ValueError, re.error) as exc:
        return tool_error(str(exc))
    chain_id = uuid.uuid4().hex
    directory = get_hermes_home() / "logs" / "guarded-chains"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{chain_id}.jsonl"
    receipts = []
    # One owned file per chain avoids interleaved/concurrent append ambiguity.
    # The certificate has no command/output payload, only session linkage.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        _persist(stream, {"type": "chain_start", "chain_id": chain_id,
                          **{key: ids.get(key) for key in ("session_id", "task_id", "tool_call_id", "turn_id")}})
        for index, step in enumerate(steps):
            active = ReplayStep(chain_id, index, step)
            start = time.monotonic()
            with bind_step(active), suppress_post_tool_call_hook(False):
                call_args = {"command": step.command, "timeout": step.timeout_s}
                if step.cwd is not None:
                    call_args["workdir"] = step.cwd
                result = handle_function_call(
                    "terminal", call_args, task_id=ids.get("task_id"), session_id=ids.get("session_id"),
                    tool_call_id=f"{chain_id}:{index}", turn_id=ids.get("turn_id"),
                    api_request_id=ids.get("api_request_id"), conversation_id=ids.get("conversation_id"),
                    user_task=ids.get("user_task"),
                )
            try:
                detail = json.loads(result)
            except (TypeError, ValueError):
                detail = {"error": "Terminal returned a non-JSON result", "output": str(result)}
            if not isinstance(detail, dict):
                detail = {"error": "Terminal returned a non-object result", "output": str(result)}
            # A refusal or a middleware short circuit never reached guard evaluation.
            passed = active.guard_passed and not detail.get("error")
            active.guard_passed = passed
            receipt = {"name": step.name, "exit_code": detail.get("exit_code"),
                       "duration_ms": int((time.monotonic() - start) * 1000), **active.certificate()}
            _persist(stream, {"type": "step_span", "tool_name": "terminal",
                              "tool_call_id": f"{chain_id}:{index}", **receipt})
            receipts.append(receipt)
            if not passed:
                return json.dumps({"success": False, "chain_id": chain_id, "step_count": len(receipts),
                                   "receipts": receipts, "failed_step": {**detail, **receipt},
                                   "trace_path": str(path)}, ensure_ascii=False)
    return json.dumps({"success": True, "chain_id": chain_id, "step_count": len(receipts),
                       "receipts": receipts, "trace_path": str(path)}, ensure_ascii=False)


def _deadline_floor(args: dict) -> float:
    try:
        return float(sum(step.timeout_s + 90 for step in parse_steps(args.get("steps"))))
    except (ValueError, re.error):
        return 1.0


registry.register(name="run_guarded_chain", toolset="terminal", schema=SCHEMA,
                  handler=run_guarded_chain, check_fn=check_terminal_requirements,
                  emoji="💻", max_result_size_chars=float("inf"), deadline_floor=_deadline_floor)
