"""One bounded plugin policy per compaction cycle, with fresh adoption-time state.

The policy must precede trigger/status decisions, not just prompt construction. It is
reused by the prepared worker and the eventual splice; only deferred appendix suppliers
run at adoption. No plugin runs against mutable compressor state or an unbounded join.
"""
from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from typing import Any, Callable

from session_rules.compaction_brief import HANDOFF_PREFIX

logger = logging.getLogger(__name__)
_LIMIT = 4_000
_TIMEOUT = 2.0
_slots = threading.BoundedSemaphore(2)


@dataclass(frozen=True)
class Brief:
    instructions: str = ""
    framing: str = "reference"
    appendix: tuple[str | Callable[[], str], ...] = ()
    quiet: bool = False
    threshold_ratio: float = 1.0


def record_error(reason: str) -> None:
    """Closed, opt-in metric; never record callback text, identifiers or secrets."""
    from hermes_cli.observability.shared_metrics_events import _emit

    logger.warning("compaction_brief_hook_error reason=%s", reason)
    _emit("hermes.compaction_brief_hook_error.count", lambda: {"reason": reason})


def _bounded(callback: Callable[[], Any]) -> Any:
    from agent.memory_provider import spawn_context_thread

    if not _slots.acquire(blocking=False):
        raise TimeoutError("compaction brief workers busy")
    done = threading.Event()
    outcome: list[Any] = []

    def run() -> None:
        try:
            outcome.append((True, callback()))
        except (Exception, SystemExit) as exc:  # health: allow BLE001 -- untrusted plugin boundary; caller discards the whole directive
            outcome.append((False, exc))
        finally:
            _slots.release()
            done.set()

    try:
        thread = spawn_context_thread(run, name="compaction-brief")
        thread.start()
    except (RuntimeError, OSError):
        _slots.release()
        raise
    if not done.wait(_TIMEOUT):
        raise TimeoutError("compaction brief deadline")
    success, value = outcome[0]
    if not success:
        raise RuntimeError("compaction brief callback failed") from value
    return value


def _redact(text: str) -> str:
    from agent.context_compressor import _redact_compaction_text

    # Redact before clipping: cutting through a credential can defeat pattern matching.
    return _redact_compaction_text(text)[:_LIMIT]


def _parse(results: list[Any]) -> Brief:
    instructions, appendix = [], []
    framing, quiet, ratio = "reference", False, 1.0
    for result in results:
        if result is None:
            continue
        if not isinstance(result, dict):
            raise ValueError("expected mapping")
        text = result.get("instructions", "")
        frame = result.get("framing", "reference")
        extra = result.get("appendix", "")
        silent = result.get("quiet", False)
        multiplier = result.get("threshold_ratio", 1.0)
        if not isinstance(text, str) or frame not in ("reference", "handoff"):
            raise ValueError("invalid instructions/framing")
        if not (isinstance(extra, str) or callable(extra)) or type(silent) is not bool:
            raise ValueError("invalid appendix/quiet")
        if type(multiplier) not in (int, float) or (isinstance(multiplier, float) and not math.isfinite(multiplier)):
            raise ValueError("invalid threshold ratio")
        instructions.append(_redact(text))
        if extra:
            appendix.append(extra)
        framing = "handoff" if frame == "handoff" else framing
        quiet |= silent
        ratio = min(ratio, max(0.5, min(1.0, multiplier)))
    return Brief("\n\n".join(instructions)[:_LIMIT], framing, tuple(appendix), quiet, ratio)


def _invoke(payload: dict[str, Any]) -> Brief:
    from agent.safe_worker_policy import safe_worker_enabled
    from hermes_cli.plugins import _delivery_manager

    if safe_worker_enabled():
        return Brief()
    manager = _delivery_manager()
    callbacks = manager.iter_hook_callbacks("on_compaction_brief")
    # Invoke at this bounded boundary rather than invoke_hook's exception-swallowing
    # observer path: an exception must invalidate the directive and emit our metric.
    return _parse([manager._invoke_hook_callback(cb, payload) for cb in callbacks])


def _lock(compressor: Any) -> Any:
    return compressor.__dict__.setdefault("_brief_lock", threading.RLock())


def get(compressor: Any, *, origin: str | None = None, approx_tokens: int | None = None) -> Brief:
    # Concurrent status/trigger readers must not mistake the recursion sentinel below
    # for a resolved policy. The prepared worker shares this lock with its owner.
    with _lock(compressor):
        return _get(compressor, origin=origin, approx_tokens=approx_tokens)


def _get(compressor: Any, *, origin: str | None, approx_tokens: int | None) -> Brief:
    """Resolve once before the trigger; the worker reuses the same immutable policy."""
    session = getattr(compressor, "_session_id", "")
    epoch = getattr(getattr(compressor, "prepared_compaction", None), "brief_generation", 0)
    cached = getattr(compressor, "_compaction_brief", None)
    if (cached is not None and getattr(compressor, "_brief_session", None) == (session, epoch)
            and (origin is None or origin == getattr(compressor, "_brief_origin", None))):
        return cached
    # Bind a default before reading threshold_tokens (which may resolve window budgets).
    compressor._brief_session = (session, epoch)
    compressor._brief_origin = origin or "sync"
    default = Brief()
    compressor._compaction_brief = default
    if not session:
        return compressor._compaction_brief
    from hermes_cli.plugins import hook_unused_nowait

    if hook_unused_nowait("on_compaction_brief"):
        return compressor._compaction_brief
    payload = {
        "session_id": session, "platform": getattr(compressor, "_brief_platform", ""),
        "session_title": getattr(compressor, "_brief_title", ""), "origin": compressor._brief_origin,
        "approx_tokens": compressor.last_prompt_tokens if approx_tokens is None else approx_tokens,
        "threshold_tokens": compressor.threshold_tokens,
    }
    try:
        def resolve() -> Brief:
            store = compressor._store_interface()
            if store is not None:
                payload["session_title"] = store.sessions.get_title(session) or payload["session_title"]
            elif getattr(compressor, "_session_db", None) is not None:
                payload["session_title"] = compressor._session_db.get_session_title(session) or payload["session_title"]
            return _invoke(payload)
        result = _bounded(resolve)
    except TimeoutError:
        record_error("timeout")
    except (Exception, SystemExit):  # health: allow BLE001 -- optional plugin policy must never stop compaction
        record_error("invalid_or_exception")
    else:
        # Session binding/reset and prepared discard may advance while the optional
        # callback runs. Old policy has no authority over that new owner/cycle.
        current_epoch = getattr(getattr(compressor, "prepared_compaction", None), "brief_generation", 0)
        if (getattr(compressor, "_session_id", ""), current_epoch) == (session, epoch) and compressor._compaction_brief is default:
            compressor._compaction_brief = result
    return compressor._compaction_brief or Brief()


def begin_cycle(compressor: Any, *, origin: str | None = None, approx_tokens: int | None = None) -> Brief:
    """A consumed policy stays for completion status, but not the next trigger/pass."""
    with _lock(compressor):
        if getattr(compressor, "_brief_consumed", False):
            compressor._compaction_brief = None
            compressor._brief_consumed = False
        return get(compressor, origin=origin, approx_tokens=approx_tokens)


def poll(compressor: Any, approx_tokens: int | None) -> None:
    # Below the lowest admissible trigger no directive could change the decision.
    # Do not freeze title-dependent policy during startup or ordinary low-token turns.
    from agent.prepared_compaction import PREPARE_BAND_RATIO

    tokens = compressor.last_prompt_tokens if approx_tokens is None else approx_tokens
    if tokens >= compressor.threshold_tokens * 0.5 * (1 - PREPARE_BAND_RATIO):
        begin_cycle(compressor, approx_tokens=approx_tokens)


def instructions(compressor: Any, messages: list[dict[str, str]]) -> None:
    policy = get(compressor)
    if policy.instructions:
        messages[0]["content"] += "\n\nCOMPACTION BRIEF INSTRUCTIONS:\n" + policy.instructions


def adopt(compressor: Any, summary: str, policy: Brief | None = None) -> str:
    """Frame the adopted brief; appendix suppliers read current state only here."""
    from agent.context_compressor import SUMMARY_PREFIX

    policy = policy or get(compressor)
    if policy.framing == "handoff" and summary.startswith(SUMMARY_PREFIX):
        summary = HANDOFF_PREFIX + summary[len(SUMMARY_PREFIX):]
    if policy.appendix:
        try:
            def fetch() -> str:
                parts = [item() if callable(item) else item for item in policy.appendix]
                if any(not isinstance(part, str) for part in parts):
                    raise ValueError("invalid appendix text")
                return _redact("\n\n".join(parts))
            appendix = _bounded(fetch)
        except TimeoutError:
            record_error("timeout")
        except (Exception, SystemExit):  # health: allow BLE001 -- fresh optional appendix must not discard a healthy summary
            record_error("invalid_or_exception")
        else:
            if appendix:
                summary += "\n\nCURRENT STATE APPENDIX:\n" + appendix
    compressor._compaction_brief = policy
    compressor._brief_consumed = True
    return summary

