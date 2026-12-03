"""Content-free per-attempt compression telemetry (attempt log line, Relay mark, shared metric).

Sibling of ``agent/conversation_compression.py`` (the facade), which imports it at module level; this
module must never import the facade (import cycle). It logs under the facade's logger name so log
consumers keep one source.
"""

from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
import threading
import time
import uuid
from typing import Any

from agent.compaction_events import publish_attempt
from hermes_constants import get_hermes_home

logger = logging.getLogger("agent.conversation_compression")
_ROLLUP_LOCK = threading.Lock()
_MAX_ROLLUP_SESSIONS = 500


def _flock_ex(fh: Any) -> None:
    try:
        import fcntl
    except ImportError:
        return
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)


def _flock_un(fh: Any) -> None:
    try:
        import fcntl
    except ImportError:
        return
    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _trim_per_session(per: dict[str, Any], data: dict[str, Any]) -> None:
    evicted_sessions = int(data.get("evicted_sessions_count") or 0)
    if len(per) > _MAX_ROLLUP_SESSIONS:
        oldest = sorted(per.items(), key=lambda kv: int(kv[1].get("at") or 0) if isinstance(kv[1], dict) else 0)
        for old_k, old_v in oldest[: len(per) - _MAX_ROLLUP_SESSIONS]:
            per.pop(old_k, None)
            if isinstance(old_v, dict) and int(old_v.get("count") or 0) > 0:
                evicted_sessions += 1
    data["evicted_sessions_count"] = evicted_sessions


def _persist_compaction_rollup(
    sid: str,
    *,
    reclaimed: int,
    tokens_before: int,
    tokens_after: int,
    prepared_summary: bool = False,
) -> None:
    """Persist cumulative compaction/micro-compaction metrics into ``compaction_telemetry.json``."""
    cache_dir = Path(get_hermes_home()) / "cache"
    rollup_path = cache_dir / "compaction_telemetry.json"
    lock_path = cache_dir / "compaction_telemetry.lock"
    cache_dir.mkdir(parents=True, exist_ok=True)

    with _ROLLUP_LOCK:
        with lock_path.open("a+", encoding="utf-8") as lf:
            _flock_ex(lf)
            try:
                data: dict[str, Any] = {}
                if rollup_path.is_file():
                    try:
                        parsed = json.loads(rollup_path.read_text(encoding="utf-8-sig"))
                        if isinstance(parsed, dict):
                            data = parsed
                    except (OSError, json.JSONDecodeError):
                        data = {}

                data["compactions_total"] = int(data.get("compactions_total") or 0) + 1
                data["tokens_reclaimed_total"] = int(data.get("tokens_reclaimed_total") or 0) + reclaimed
                data["tokens_before_total"] = int(data.get("tokens_before_total") or 0) + max(0, tokens_before)
                data["tokens_after_total"] = int(data.get("tokens_after_total") or 0) + max(0, tokens_after)
                if prepared_summary:
                    data["prepared_hits_total"] = int(data.get("prepared_hits_total") or 0) + 1
                else:
                    data["prepared_hits_total"] = int(data.get("prepared_hits_total") or 0)

                per = data.get("per_session")
                if not isinstance(per, dict):
                    per = {}
                now_ts = int(time.time())
                if sid:
                    entry = per.get(sid) if isinstance(per.get(sid), dict) else {}
                    entry["count"] = int(entry.get("count") or 0) + 1
                    entry["reclaimed"] = int(entry.get("reclaimed") or 0) + reclaimed
                    entry["last_reclaimed"] = reclaimed
                    entry["at"] = now_ts
                    per[sid] = entry
                    _trim_per_session(per, data)

                counts = [
                    int(v.get("count") or 0)
                    for v in per.values()
                    if isinstance(v, dict) and int(v.get("count") or 0) > 0
                ]
                active_affected = len(counts)
                data["per_session"] = per
                data["sessions_affected"] = active_affected + int(data.get("evicted_sessions_count") or 0)
                data["session_hits_max"] = max(counts) if counts else 0
                data["session_hits_avg"] = round(sum(counts) / active_affected, 2) if active_affected else 0.0
                data["session_hits"] = {
                    "sum": sum(counts),
                    "count": active_affected,
                    "buckets": {
                        "le_1": sum(1 for c in counts if c <= 1),
                        "le_2": sum(1 for c in counts if c <= 2),
                        "le_5": sum(1 for c in counts if c <= 5),
                        "le_10": sum(1 for c in counts if c <= 10),
                        "le_inf": active_affected,
                    },
                }
                data["updated_at"] = now_ts
                tmp = rollup_path.with_name(f".{rollup_path.name}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
                os.replace(tmp, rollup_path)
            finally:
                _flock_un(lf)


def _record_compaction_rollup(agent: Any, compressor: Any, payload: dict[str, Any]) -> None:
    """Persist cumulative compaction & reclaimed-token rollup + update live compressor counters."""
    reclaimed = max(0, int(payload.get("tokens_reclaimed") or 0))
    sid = str(payload.get("session_id") or getattr(agent, "session_id", "") or "").strip()
    if compressor is not None:
        prev_sid = getattr(compressor, "_compaction_reclaimed_sid", "")
        cur_count = getattr(compressor, "compression_count", 0)
        cur_count_int = cur_count if isinstance(cur_count, int) and not isinstance(cur_count, bool) else 0
        prev_count = getattr(compressor, "_compaction_reclaimed_count", 0)
        reset_seen = (sid != prev_sid and bool(sid or prev_sid)) or cur_count_int < prev_count
        prev_total = 0 if reset_seen else int(getattr(compressor, "compaction_tokens_reclaimed", 0) or 0)
        compressor.compaction_tokens_reclaimed = prev_total + reclaimed
        compressor.last_compaction_tokens_reclaimed = reclaimed
        compressor._compaction_reclaimed_sid = sid
        compressor._compaction_reclaimed_count = cur_count_int

    _persist_compaction_rollup(
        sid,
        reclaimed=reclaimed,
        tokens_before=int(payload.get("tokens_before") or 0),
        tokens_after=int(payload.get("tokens_after") or 0),
        prepared_summary=bool(payload.get("prepared_summary")),
    )


def record_micro_compaction_rollup(
    session_id: str,
    *,
    tokens_before: int | None,
    tokens_after: int | None,
) -> None:
    """Fold absorbed/defrag micro-compaction token savings into the durable compaction rollup."""
    if tokens_before is None or tokens_after is None or tokens_before <= tokens_after:
        return
    _persist_compaction_rollup(
        str(session_id or "").strip(),
        reclaimed=int(tokens_before - tokens_after),
        tokens_before=int(tokens_before),
        tokens_after=int(tokens_after),
        prepared_summary=False,
    )


# Caller-side abort verdicts that only restate an outcome the compressor already classified more precisely:
# ``no_progress`` ("the transcript came back unchanged") covers the structural no-ops
# (``no_compressible_window``, ``insufficient_messages``, ``empty_post_handoff_window``) and
# ``summary_generation_aborted`` covers the terminal summary failures (``summary_auth_failure``,
# ``summary_overload_failure``, ...). The emitter keeps the compressor's class for these so the attempt log
# says WHY, not just THAT (#131412). Every other caller label names an event the compressor cannot see
# (fence cancelled, superseded, rollback, pool saturated, ...) and still wins.
_GENERIC_ABORT_VERDICTS = frozenset({"no_progress", "summary_generation_aborted"})


def _snapshot_compression_effect_input(messages: list, verbatim_tail: list | None) -> list | None:
    """Content-only snapshot for final effect accounting; telemetry must never break compression."""
    try:
        if not verbatim_tail:
            return messages
        from hermes_cli.partial_compress import rejoin_compressed_head_and_tail

        return rejoin_compressed_head_and_tail(messages, copy.deepcopy(verbatim_tail))
    except Exception:
        logger.debug("failed to snapshot compression effect input", exc_info=True)
        return None


def _record_committed_attempt_effect(
    agent: Any, messages_before: list | None, messages_after: list, verbatim_tail: list | None, split_status: str,
) -> None:
    """Finalize effect fields from the transcript shape that crossed the commit boundary."""
    if messages_before is None:
        return
    try:
        if verbatim_tail and split_status == "not_applicable":
            from hermes_cli.partial_compress import rejoin_compressed_head_and_tail

            # Without a SessionDB, the manual-compression caller performs this rejoin after compress_context returns.
            messages_after = rejoin_compressed_head_and_tail(messages_after, verbatim_tail)
        recorder = getattr(agent.context_compressor, "_record_committed_compression_effect", None)
        if callable(recorder):
            recorder(messages_before, messages_after)
    except Exception:
        logger.debug("failed to record committed compression effect", exc_info=True)


def _attempt_seed(
    agent: Any, *, attempt_began: bool = True, attempt_seed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """This attempt's id, the session it started in, and its trigger.

    ``attempt_seed`` is the attempt's own copy and wins: the agent's current-attempt fields belong to the newest
    attempt, so a stalled attempt unwinding after its fallback began would otherwise log the fallback's identity.
    An emit with no attempt begun (pool saturation) gets a fresh id and an unknown trigger."""
    if attempt_seed:
        return dict(attempt_seed)
    attempt_id = getattr(agent, "_compression_attempt_id", None) if attempt_began else None
    return {
        "attempt_id": attempt_id or uuid.uuid4().hex, "session_id": getattr(agent, "session_id", "") or "",
        "trigger_source": "unknown",
    }


def _log_attempt_record(payload: dict[str, Any]) -> None:
    """The one attempt log line; ``scripts/micro_compaction_report.py`` parses this prefix."""
    logger.info("context compression attempt telemetry: %s", json.dumps(payload, sort_keys=True, separators=(",", ":")))


# Fields describing the rewritten transcript; the input-side counts (messages_before, tokens_before) stay.
_CANDIDATE_EFFECT_FIELDS = ("messages_after", "tokens_after", "tokens_reclaimed", "items_dropped")


def _emit_compression_attempt_telemetry(
    agent: Any, *, started_at: float, commit_status: str, split_status: str, failure_class: str | None = None,
    commit_started_at: float | None = None, include_last_telemetry: bool = True,
    attempt_seed: dict[str, Any] | None = None, history_rewritten: bool | None = None,
) -> None:
    """Emit one content-free JSON log line for a compression attempt.

    ``include_last_telemetry=False`` is for emits that fire without an attempt having begun
    (pool-saturation refusals): they must not hydrate from the previous attempt's numbers.
    ``attempt_seed`` is the emitting attempt's own seed (see ``_attempt_seed``).
    ``history_rewritten`` (commit path only) says whether the returned transcript replaced the input, which
    a split that failed after publishing the compacted history still did."""
    try:
        compressor = agent.context_compressor
        telemetry = getattr(compressor, "_last_compression_telemetry", None) if include_last_telemetry else None
        seed = _attempt_seed(agent, attempt_began=include_last_telemetry, attempt_seed=attempt_seed)
        own = isinstance(telemetry, dict) and telemetry.get("attempt_id") == seed["attempt_id"]
        if not own:
            # Before dispatch the compressor still holds the previous attempt's dict, a pre-commit restore puts
            # it back, and a newer attempt may have seeded its own: describe THIS attempt from its seed, never
            # another's numbers.
            telemetry = {**seed, "method": "none"}
        payload = dict(telemetry)
        payload.setdefault("event", "compression_attempt")
        payload.setdefault("route", "hermes")
        payload.setdefault("attempt_id", seed["attempt_id"])
        payload.setdefault("session_id", seed["session_id"])
        payload.update(
            total_duration_ms=int((time.monotonic() - started_at) * 1000), commit_status=commit_status,
            split_status=split_status,
        )
        if history_rewritten is not None:
            payload["history_rewritten"] = history_rewritten
        if commit_status != "committed" and not history_rewritten:
            # A refused or rolled-back candidate never reached the transcript: report no effect it did not have.
            for key in _CANDIDATE_EFFECT_FIELDS:
                payload.pop(key, None)
        if commit_started_at is not None:
            telemetry["commit_ms"] = payload["commit_ms"] = max(0, int((time.monotonic() - commit_started_at) * 1000))
        # Defer only to THIS attempt's class: an abort restore can put the previous attempt's telemetry back.
        if failure_class and not (failure_class in _GENERIC_ABORT_VERDICTS and own and payload.get("failure_class")):
            payload["failure_class"] = failure_class
        payload.setdefault("chunking", False)
        payload.setdefault("chunk_count", 0)
        # The compressor's fallback flags are this attempt's only when its telemetry is.
        payload["fallback_used"] = bool(
            payload.get("fallback_used")
            or own and (
                getattr(compressor, "_last_summary_fallback_used", False)
                or getattr(compressor, "_last_aux_model_failure_model", None)
            )
        )
        _log_attempt_record(payload)
        publish_attempt(agent, payload)
        if commit_status == "committed" or history_rewritten:
            _record_compaction_rollup(agent, compressor, payload)
        from hermes_cli.observability.shared_metrics_events import finish_compression_attempt

        finish_compression_attempt(
            commit_status, payload.get("failure_class"), getattr(agent.context_compressor, "context_length", None), agent=agent,
        )
        state = getattr(compressor, "prepared_compaction", None)
        spliced = payload.get("prepared_summary") or (
            state is not None and state.spliced_attempt_id is not None and state.spliced_attempt_id == seed["attempt_id"])
        if spliced and commit_status != "committed":
            from hermes_cli.observability.shared_metrics_prepared_compaction import record_prepared_compaction

            record_prepared_compaction("compaction_failed", failure_class=payload.get("failure_class") or "")
    except Exception as exc:
        logger.debug("failed to emit compression attempt telemetry: %s", exc, exc_info=True)


def _emit_aborted_attempt_telemetry(
    agent: Any, started_at: float, failure_class: str | None, attempt_seed: dict[str, Any] | None = None,
) -> None:
    _emit_compression_attempt_telemetry(
        agent, started_at=started_at, commit_status="aborted", split_status="aborted", failure_class=failure_class,
        attempt_seed=attempt_seed,
    )


def _emit_bypassed_attempt_telemetry(
    agent: Any, started_at: float, *, commit_status: str, failure_class: str | None, approx_tokens: Any,
    route: str = "hermes", method: str = "none", attempt_seed: dict[str, Any] | None = None,
) -> None:
    """Log one attempt that never reached the local compressor: an automatic gate blocked it, Codex owns the
    thread, or the session lease showed another path already owns the work. The compressor's telemetry still
    describes an earlier attempt, so this record starts from the attempt seed. Shared metrics have never
    counted these exits and still do not."""
    try:
        compressor = getattr(agent, "context_compressor", None)
        payload = {
            "event": "compression_attempt", "route": route, "method": method, "failure_class": failure_class,
            **_attempt_seed(agent, attempt_seed=attempt_seed),
            "main_provider": getattr(agent, "provider", "") or "", "main_model": getattr(agent, "model", "") or "",
            # Private caches only: the public properties can trigger a synchronous context-length probe.
            "main_context_limit": getattr(compressor, "_resolved_context_length", None),
            "effective_threshold": getattr(compressor, "_threshold_tokens", None),
            "current_estimated_tokens": approx_tokens if isinstance(approx_tokens, int) else None,
            "total_duration_ms": int((time.monotonic() - started_at) * 1000), "commit_status": commit_status,
            "split_status": "not_applicable", "fallback_used": False,
        }
        _log_attempt_record(payload)
        publish_attempt(agent, payload)
    except Exception as exc:
        logger.debug("failed to emit compression attempt telemetry: %s", exc, exc_info=True)
    finally:
        # compress_context opened the thread-local shared-metric lifecycle before reaching this exit.
        # Bypassed attempts are log-only, so retire that lifecycle explicitly; otherwise an unrelated
        # pool-saturation emit on the same thread can consume its trigger and token count.
        try:
            from hermes_cli.observability.shared_metrics_events import discard_compression_attempt

            discard_compression_attempt()
        except Exception:
            logger.debug("failed to discard bypassed compression metric", exc_info=True)


def _emit_blocked_attempt_telemetry(
    agent: Any, started_at: float, approx_tokens: Any, attempt_seed: dict[str, Any] | None, reason: str,
) -> None:
    """Record an automatic attempt the breaker gate refused for ``reason`` (the gate's block reason). The class keeps
    only the guard's name (``blocked:cooldown``, ``blocked:structural_backoff``, ``blocked:ineffective``), never its
    seconds."""
    _emit_bypassed_attempt_telemetry(
        agent, started_at, commit_status="blocked", failure_class=f"blocked:{reason.split(':', 1)[0]}",
        approx_tokens=approx_tokens, attempt_seed=attempt_seed,
    )
