"""Shared generic loop after admission/context construction or UPDATE restoration."""
from __future__ import annotations

import time
from typing import Any

from agent.turn_retry_state import TurnRetryState


def drive_turn_loop(agent: Any, state: Any, *, prelude_action: str = "continue") -> dict[str, Any]:
    # Phase helpers themselves depend on the loop's compatibility helpers.
    from agent import conversation_loop as loop

    s = state
    while prelude_action != "break" and (
        (s.api_call_count < agent.max_iterations and agent.iteration_budget.remaining > 0) or agent._budget_grace_call
    ):
        if loop._run_phase(loop.begin_iteration, agent, s).action == "break":
            break
        loop._run_phase(loop.prepare_iteration, agent, s)
        loop._run_phase(loop.route_change_offload, agent, s)
        loop._run_phase(loop.assemble_api_request, agent, s)
        gate = loop._run_phase(loop.run_preflight_gate, agent, s)
        if gate.action == "return":
            return gate.result
        if gate.action == "break":
            break
        if gate.action == "continue":
            continue
        loop._run_phase(loop.announce_api_call, agent, s)
        s.api_start_time, s.retry_count, s.max_retries = time.time(), 0, agent._api_max_retries
        s._retry, s.finish_reason, s.response, s.api_kwargs = TurnRetryState(), "stop", None, None
        s.api_request_id = agent._current_api_request_id = f"{s.turn_id}:api:{s.api_call_count}"
        early_result = loop._run_api_retry_loop(agent, s)
        if early_result is not None:
            return early_result
        restart = loop._run_phase(loop.apply_retry_restarts, agent, s)
        if restart.action == "break":
            break
        if restart.action == "continue":
            continue
        try:
            intake = loop._run_phase(loop.normalize_model_response, agent, s)
            if intake.action == "return":
                return intake.result
            if intake.action == "continue":
                continue
            loop.stage_turn_meter(agent, s.messages, s.api_call_count, response=s.response, context_tokens=s.approx_tokens)
            verdict = loop._run_phase(
                loop.run_tool_round if s.assistant_message.tool_calls else loop.finish_text_response, agent, s)
            loop.attach_pending_turn_meter(agent, s.messages)
            if verdict.action == "return":
                return verdict.result
            if verdict.action == "break":
                break
        except Exception as exc:  # health: allow BLE001 -- original loop recovery boundary delegates classification and traceback logging to handle_outer_loop_error
            if loop._run_phase(loop.handle_outer_loop_error, agent, s, e=exc).action == "break":
                break
            continue
        # Publication may have committed even if its ACK was lost. It must not
        # enter provider retry/finalization as though the original still owned
        # an executable admission.
        if verdict.action == "continue" and s.assistant_message.tool_calls:
            from agent.update_checkpoint.cut import checkpoint_after_tool
            checkpoint_after_tool(agent, s)
    result = loop._finalize_from_state(agent, s)
    if s._compression_timeout_exhausted:
        result.update(error=loop._COMPRESSION_TIMEOUT_FINAL_RESPONSE, partial=True, compression_exhausted=True)
    return result
