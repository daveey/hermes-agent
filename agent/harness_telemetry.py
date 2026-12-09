"""Local session provenance for prompt/tool-surface A/B comparisons."""

import json
import logging

from agent.agent_init_session import agent_interface
from agent.model_metadata import estimate_tokens_rough
from agent.system_prompt import _harness_profile

logger = logging.getLogger(__name__)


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
    logger.info("Session harness telemetry: session=%s %s", agent.session_id, metadata)
