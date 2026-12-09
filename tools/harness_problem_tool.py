"""Unattended harness friction reporting tool.

Writes structured JSONL records for offline diagnosis of credential, missing-file,
tool-failure, environment, or prompt-conflict friction without mutating Kanban card state.
Above 2 MiB (HERMES_FRICTION_LOG_MAX_BYTES overrides in bytes), retain complete
records from the recent half-cap tail before appending; invalid/nonpositive caps use 2 MiB.
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Optional

from agent.redact import redact_sensitive_text
from hermes_constants import get_hermes_home
from tools.registry import no_cache_check_fn, registry

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    _fcntl = None

logger = logging.getLogger(__name__)

HARNESS_PROBLEM_CATEGORIES: tuple[str, ...] = (
    "credential",
    "missing_file",
    "tool_failure",
    "environment",
    "prompt_conflict",
    "other",
)

_MAX_SYMPTOM_CHARS = 2000
_MAX_PATH_CHARS = 500
_MAX_EVIDENCE_CHARS = 4000
_WRITE_LOCK = threading.Lock()

REPORT_HARNESS_PROBLEM_SCHEMA: dict[str, Any] = {
    "name": "report_harness_problem",
    "description": (
        "Log a harness, credential, or environment issue to the friction log. "
        "Covers missing files, tool failures, and prompt conflicts without "
        "affecting task or board state."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "category": {
                "type": "string",
                "enum": list(HARNESS_PROBLEM_CATEGORIES),
                "description": "Friction category.",
            },
            "symptom": {
                "type": "string",
                "description": "Concise description of the problem encountered.",
            },
            "tool_or_path": {
                "type": "string",
                "description": "Optional tool name, command, or file path involved.",
            },
            "evidence": {
                "type": "string",
                "description": "Optional brief error snippet or diagnostic evidence.",
            },
        },
        "required": ["category", "symptom"],
    },
}


def _friction_log_path() -> Path:
    override = (
        os.environ.get("HERMES_FRICTION_LOG")  # health: allow HX002 -- unattended harness friction log path override
        or ""
    ).strip()
    if override:
        return Path(override).expanduser()
    return get_hermes_home() / "logs" / "harness-friction.jsonl"


def _resolve_task_id(explicit: Optional[str] = None) -> Optional[str]:
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    raw = (
        os.environ.get("HERMES_KANBAN_TASK")
        or os.environ.get("HERMES_CONTROL_PLANE_CARD_ID")  # health: allow HX002 -- Aurora worker daemon runtime card-id binding
        or ""
    ).strip()
    return raw or None


def _resolve_session_id(explicit: Optional[str] = None) -> Optional[str]:
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    raw = (
        os.environ.get("HERMES_SESSION_ID")  # health: allow HX002 -- runtime session-id correlation for friction logs
        or ""
    ).strip()
    return raw or None


@no_cache_check_fn
def check_harness_problem_mode() -> bool:
    """Available in unattended/kanban runs or whenever HERMES_FRICTION_LOG is configured."""
    if (os.environ.get("HERMES_FRICTION_LOG") or "").strip():  # health: allow HX002 -- unattended harness friction log path override
        return True
    from tools.kanban_tools import _check_kanban_mode  # health: allow PLC0415 -- avoid import-time coupling between tool modules

    return _check_kanban_mode()


def _sanitize_text(value: Any, limit: int, *, redact: bool) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if redact:
        text = redact_sensitive_text(text)
    if len(text) > limit:
        text = text[:limit]
    return text


def _append_jsonl_atomic(path: Path, record: dict[str, Any]) -> None:
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        cap = int(os.environ.get("HERMES_FRICTION_LOG_MAX_BYTES", "2097152"))  # health: allow HX002 -- worker friction retention override
    except ValueError:
        cap = 2097152
    if cap <= 0:
        cap = 2097152
    path.parent.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK:
        with open(path, "a+b") as fh:
            if _fcntl is not None:
                _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX)
            try:
                size = os.fstat(fh.fileno()).st_size
                if size > cap:
                    # Keep the inode: another process may already be waiting on its flock.
                    fh.seek(max(0, size - cap // 2))
                    tail = fh.read().partition(b"\n")[2]
                    fh.seek(0)
                    fh.truncate()
                    fh.write(tail)
                fh.write(line)
                fh.flush()
            finally:
                if _fcntl is not None:
                    _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)


def report_harness_problem(
    category: str,
    symptom: str,
    tool_or_path: Optional[str] = None,
    evidence: Optional[str] = None,
    *,
    task_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    """Append a structured friction record to the harness friction JSONL log."""
    clean_symptom = _sanitize_text(symptom, _MAX_SYMPTOM_CHARS, redact=True)
    if not clean_symptom:
        return json.dumps({"ok": False, "error": "symptom must be a non-empty string"})

    raw_cat = str(category or "").strip().lower()
    norm_cat = raw_cat if raw_cat in HARNESS_PROBLEM_CATEGORIES else "other"

    record = {
        "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "category": norm_cat,
        "symptom": clean_symptom,
        "tool_or_path": _sanitize_text(tool_or_path, _MAX_PATH_CHARS, redact=True),
        "evidence": _sanitize_text(evidence, _MAX_EVIDENCE_CHARS, redact=True),
        "task_id": _resolve_task_id(task_id),
        "session_id": _resolve_session_id(session_id),
    }

    log_path = _friction_log_path()
    try:
        _append_jsonl_atomic(log_path, record)
    except OSError as exc:
        logger.warning("Failed to append harness friction record to %s: %s", log_path, exc)
        return json.dumps({"ok": False, "error": f"Failed to write friction log: {exc}"})

    return json.dumps({
        "ok": True,
        "recorded": True,
        "category": norm_cat,
        "path": str(log_path),
    }, ensure_ascii=False)


registry.register(
    name="report_harness_problem",
    toolset="kanban",
    schema=REPORT_HARNESS_PROBLEM_SCHEMA,
    handler=lambda args, **kw: report_harness_problem(
        category=args.get("category", "other"),
        symptom=args.get("symptom", ""),
        tool_or_path=args.get("tool_or_path"),
        evidence=args.get("evidence"),
        task_id=kw.get("task_id"),
        session_id=kw.get("session_id"),
    ),
    check_fn=check_harness_problem_mode,
    description=REPORT_HARNESS_PROBLEM_SCHEMA["description"],
    emoji="🩹",
)
