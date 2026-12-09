"""Local session provenance for prompt/tool-surface A/B comparisons."""

import json
import logging
import threading

from agent.agent_init_session import agent_interface
from agent.model_metadata import estimate_tokens_rough
from agent.system_prompt import _harness_profile

logger = logging.getLogger(__name__)


def _telemetry_fast_key(agent) -> tuple:
    prompt = getattr(agent, "_cached_system_prompt", None)
    tools = getattr(agent, "tools", None) or []
    return (agent.session_id, id(prompt), len(prompt) if isinstance(prompt, str) else -1, id(tools), len(tools))


def record_harness_telemetry(agent) -> None:
    """Patch existing as well as new rows, once per prompt/session; retry failed writes.

    Counts are offline estimates of the complete system prompt and tool schemas,
    not provider-reported input usage (which also includes conversation history).
    No prompt bytes or telemetry are sent to an external service.
    """
    prompt = getattr(agent, "_cached_system_prompt", None)
    if prompt is None or getattr(agent, "_persist_disabled", False):
        return
    tools = json.dumps(getattr(agent, "tools", None) or [], sort_keys=True, ensure_ascii=False)
    snapshot = (agent.session_id, prompt, tools)
    if getattr(agent, "_harness_telemetry_snapshot", None) == snapshot:
        return
    metadata = {
        "harness_profile": _harness_profile(agent),
        "system_prompt_tokens": estimate_tokens_rough(prompt),
        "tool_schema_tokens": estimate_tokens_rough(tools),
        "prompt_token_count_method": "estimate_tokens_rough",
    }
    try:
        store = agent_interface(agent)
        if store is not None:
            store.sessions.patch_model_config(agent.session_id, metadata)
        else:
            agent._session_db.patch_session_model_config(agent.session_id, metadata)
    except Exception:
        logger.debug("Harness telemetry persistence failed; will retry", exc_info=True)
        return
    agent._harness_telemetry_snapshot = snapshot
    agent._harness_telemetry_fast_key = _telemetry_fast_key(agent)
    logger.info("Session harness telemetry: session=%s %s", agent.session_id, metadata)


def record_harness_telemetry_async(agent) -> None:
    """Schedule ``record_harness_telemetry`` off the turn-1 critical path on a
    context-propagating daemon thread (avoiding blocking the first API call on
    JSON tool-schema serialization, rough token estimation, and HTTP PATCH)."""
    prompt = getattr(agent, "_cached_system_prompt", None)
    if prompt is None or getattr(agent, "_persist_disabled", False):
        return
    fast_key = _telemetry_fast_key(agent)
    if getattr(agent, "_harness_telemetry_fast_key", None) == fast_key:
        return
    lock = getattr(agent, "_harness_telemetry_lock", None)
    if lock is None:
        lock = threading.Lock()
        agent._harness_telemetry_lock = lock
    if not lock.acquire(blocking=False):
        return

    def _run() -> None:
        try:
            record_harness_telemetry(agent)
        finally:
            lock.release()

    try:
        from agent.memory_provider import spawn_context_thread
        spawn_context_thread(_run, name="harness-telemetry").start()
    except Exception:
        lock.release()
        logger.debug("Async harness telemetry spawn failed; skipping", exc_info=True)
