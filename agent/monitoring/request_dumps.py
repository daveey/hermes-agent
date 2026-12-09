"""Provider-error diagnostics and bounded request-dump retention."""
from __future__ import annotations

import logging
import json
import time
from pathlib import Path
from typing import Any
from agent.error_classifier import _extract_error_body, _extract_status_code, _status_code_from_body

logger = logging.getLogger(__name__)


def rate_limit_dump(error: Exception | None) -> bool:
    """Conservatively omit content for SDK or structured upstream throttling, even behind HTTP 200."""
    return error is not None and (
        _extract_status_code(error) == 429 or type(error).__name__ == "RateLimitError"
        or _status_code_from_body(_extract_error_body(error)) == 429
    )


def api_error_debug_info(error: Exception) -> dict[str, Any]:
    info: dict[str, Any] = {"type": type(error).__name__, "message": str(error)}
    info.update({
        k: v for k in ("status_code", "request_id", "code", "param", "type", "body")
        if (v := getattr(error, k, None)) is not None
    })
    response_obj = getattr(error, "response", None)
    if response_obj is not None:
        try:
            info["response_status"] = getattr(response_obj, "status_code", None)
            info["response_text"] = response_obj.text
        except (AttributeError, RuntimeError) as exc:
            logger.debug("Could not extract error response details: %s", exc)
    return info


def prune_request_dumps(logs_dir: Path) -> None:
    """Best-effort retention: seven days and the newest 100 request dumps per home.

    Never follow symlinks or touch other logs; a concurrent writer/cleaner may remove a candidate.
    """
    cutoff = time.time() - 7 * 24 * 60 * 60
    candidates = []
    for path in logs_dir.glob("request_dump_*.json"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            # Legacy transcripts also live here and a session ID can start with request_dump_.
            # A filename prefix alone is neither deletion nor count authority.
            with path.open(encoding="utf-8") as stream:
                payload = json.load(stream)
            if not isinstance(payload, dict) or "messages" in payload or not all(
                key in payload for key in ("timestamp", "session_id", "reason", "request")
            ):
                continue
            candidates.append((path.stat().st_mtime, path))
        except (OSError, ValueError, UnicodeError) as exc:
            logger.debug("Could not inspect request dump %s: %s", path, exc)
    for index, (modified, path) in enumerate(sorted(candidates, reverse=True)):
        if modified >= cutoff and index < 100:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("Could not prune request dump %s: %s", path, exc)
