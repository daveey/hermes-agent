"""Live-agent custody for a self-prune transaction, independent of provider serialization."""

from __future__ import annotations

from functools import wraps
import json
import logging
import uuid
from typing import Any

from agent.context_self_prune import ContextSelfPruner
from agent.context_compressor_telemetry import emit_self_prune_telemetry
from tools.context_prune_tool import context_prune_tool

logger = logging.getLogger(__name__)


def _serialized(method):
    """Share flush custody: nobody may observe a half-published prune transaction."""
    @wraps(method)
    def locked(self, agent, *args, **kwargs):
        from agent.session_persistence import _persist_lock
        with _persist_lock(agent):
            return method(self, agent, *args, **kwargs)
    return locked


class ContextPruneRuntime:
    """One synchronous turn owner; originals stay canonical until provider acceptance.

    During validation, ordinary tool-result flushes append against the original
    history, not the candidate summary. Acceptance archives that exact source via
    the existing held-row CAS compaction writer. No trace files are created.
    """

    def __init__(self) -> None:
        self.pruner = ContextSelfPruner()
        self.turn_user: dict[str, Any] | None = None
        self.before: list[dict[str, Any]] | None = None
        self.edited_length = 0
        self.original_turn_start = 0
        self.effect: dict[str, Any] = {}
        self.messages: list | None = None
        self.turn_id: str | None = None

    @property
    def pending(self) -> bool:
        return self.pruner.self_prune_pending

    def bind_turn(self, messages: list, current_turn_start: int) -> None:
        if not self.pending and 0 <= current_turn_start < len(messages):
            self.turn_user = messages[current_turn_start]

    def turn_start(self, messages: list) -> int:
        return next((i for i, m in enumerate(messages) if m is self.turn_user), -1)

    @_serialized
    def tool(self, agent: Any, args: dict, messages: list | None, task_id: str = "default") -> str:
        if messages is None or self.turn_start(messages) < 0:
            return json.dumps({"error": "context_prune requires the live turn owner"})
        start = self.turn_start(messages)
        before = list(messages)
        result = context_prune_tool(
            args.get("action"), args.get("ranges"), messages=messages,
            pruner=self.pruner, current_turn_start=start,
        )
        effect = json.loads(result)
        if args.get("action") == "prune" and "error" not in effect:
            self.before, self.edited_length, self.original_turn_start = before, len(messages), start
            self.messages = messages
            self.turn_id = getattr(agent, "_current_turn_id", None)
            self.effect = {**effect, "attempt_id": uuid.uuid4().hex}
            # A model-directed compression is the same sanctioned cache break as auto-compaction.
            agent._usage_anchor = None
            from agent.conversation_compression import _reset_read_dedup_caches
            _reset_read_dedup_caches(task_id, session_id=getattr(agent, "session_id", "") or "")
        return result

    def persistence_messages(self, messages: list) -> list:
        if self.pending and self.before is not None:
            return self.before + messages[self.edited_length:]
        return messages

    @_serialized
    def rollback(self, agent: Any, messages: list, error: Exception) -> bool:
        original_content = next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), None)
        if not self.pruner.rollback(messages, error):
            return False
        self.turn_user = messages[self.original_turn_start]
        # Keep the human content stable for turn reanchoring and persistence overrides.
        # Only the request sidecar carries the rollback explanation, including on a steer.
        note_row = next(m for m in reversed(messages) if m.get("role") == "user")
        annotated = note_row["content"]
        note = annotated[-1]["text"] if isinstance(annotated, list) else annotated.rsplit("[harness]", 1)[-1]
        if not isinstance(annotated, list):
            note = "[harness]" + note
        api_content = note_row.get("api_content")
        if isinstance(api_content, str):
            note_row["api_content"] = api_content + "\n\n" + note
        elif isinstance(api_content, list):
            note_row["api_content"] = [*api_content, {"type": "text", "text": note}]
        else:
            note_row["api_content"] = annotated
        note_row["content"] = original_content
        emit_self_prune_telemetry(agent, self.effect, outcome="rolled_back")
        self.before = None
        return True

    @_serialized
    def cancel(self, agent: Any, messages: list) -> None:
        """Resolve before another rewrite or a turn exit; overflow protection stays enabled."""
        if not self.pending:
            return
        messages[:] = self.persistence_messages(messages)
        self.turn_user = messages[self.original_turn_start]
        self.pruner = ContextSelfPruner()
        emit_self_prune_telemetry(agent, self.effect, outcome="cancelled")
        self.before = None

    @_serialized
    def accept(self, agent: Any, messages: list, response: Any) -> bool:
        if not self.pending:
            return True
        if getattr(agent, "_session_db", None) is not None and not getattr(agent, "_persist_disabled", False):
            if agent._flush_messages_to_session_db(messages) is False:
                return False
            source = self.persistence_messages(messages)
            try:
                self._commit(agent, source, messages)
            except Exception as error:  # health: allow BLE001 -- unknown archive outcomes must stop, never replay a provider call or write
                logger.warning("Self-prune archive commit failed (%s); ending turn without replay", type(error).__name__)
                agent._incremental_persistence_failed = True
                self.pruner = ContextSelfPruner()
                self.before = None
                emit_self_prune_telemetry(agent, self.effect, outcome="commit_failed")
                return False
        self.pruner.provider_succeeded(messages)
        emit_self_prune_telemetry(agent, self.effect, outcome="accepted", response=response)
        self.before = None
        return True

    @staticmethod
    def _commit(agent: Any, source: list, messages: list) -> None:
        from agent.agent_init_session import agent_interface
        from agent.context_compressor import _DB_PERSISTED_MARKER, _archive_watermark_for, stamp_db_persisted_markers
        from agent.conversation_compression_archive import commit_compaction, coverage_for_commit

        store = agent_interface(agent)
        watermark = _archive_watermark_for(agent._session_db, agent.session_id, source, persistence=store)
        covered, unresolved = coverage_for_commit(agent._session_db, agent.session_id, source, persistence=store)
        commit_compaction(
            agent._session_db, store, agent.session_id, messages,
            watermark=watermark, covered_ids=covered, unresolved_held=unresolved, held_for_cas=source,
            carried_messages=[m for m in messages if m.get(_DB_PERSISTED_MARKER)],
        )
        stamp_db_persisted_markers(messages)
        agent._persist_user_message_idx = next((i for i, m in enumerate(messages) if m is agent._context_prune.turn_user), -1)
        agent._last_flushed_db_idx = len(messages)
        agent._db_flush_scan_prefix = None


def runtime(agent: Any) -> ContextPruneRuntime | None:
    """Old/duck-typed agents without the feature remain valid collaborators."""
    value = getattr(agent, "_context_prune", None)
    return value if isinstance(value, ContextPruneRuntime) else None


def bind_prune_turn(agent: Any, messages: list, current_turn_start: int) -> None:
    state = runtime(agent)
    if state is not None:
        state.bind_turn(messages, current_turn_start)


def prune_turn_start(agent: Any, messages: list, fallback: int) -> int:
    state = runtime(agent)
    start = state.turn_start(messages) if state is not None else -1
    return start if start >= 0 else fallback


def cancel_prune(agent: Any, messages: list) -> None:
    state = runtime(agent)
    if state is not None:
        state.cancel(agent, messages)


def finish_prune_turn(agent: Any) -> None:
    """Resolve the exact live list on all exits, including early returns/exceptions."""
    state = runtime(agent)
    if state is not None and state.messages is not None:
        state.cancel(agent, state.messages)
        state.messages = None


def prune_pending(agent: Any) -> bool:
    state = runtime(agent)
    return state is not None and state.pending
