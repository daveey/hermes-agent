"""Real SDK parsing -> per-response usage -> queued served billing identity."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest


@pytest.mark.parametrize("body_model,body_provider,headers,model,provider,status", [
    ("class:standard", None, {}, "class:standard", "pool-llm", "unknown"),
    ("gpt-4o", None, {}, "gpt-4o", "pool-llm", "unknown"),
    ("gpt-4o", "openai", {}, "gpt-4o", "openai", "estimated"),
    ("gpt-4o", "openai-codex", {}, "gpt-4o", "openai-codex", "included"),
    ("class:standard", None, {"X-Hermes-LLM-Model": "gpt-4o", "X-Hermes-LLM-Provider": "openai-codex"}, "gpt-4o", "openai-codex", "included"),
])
def test_pool_reply_accounts_served_route(tmp_path, monkeypatch, body_model, body_provider, headers, model, provider, status):
    from openai import OpenAI
    from run_agent import AIAgent
    from agent.chat_completion_headers import _chat_completion_capturing_headers
    from agent.turn_usage import record_response_usage

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    payload = {"id": "served", "object": "chat.completion", "created": 0, "model": body_model,
               "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100}}
    if body_provider:
        payload["provider"] = body_provider
    client = OpenAI(api_key="test", base_url="https://example.com/v1", http_client=httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload, headers=headers))))
    agent = AIAgent(api_key="test", base_url="https://example.com/v1", provider="pool-llm", model="class:standard",
                    api_mode="chat_completions", session_id="served-test", platform="cli", quiet_mode=True,
                    skip_context_files=True, skip_memory=True, save_trajectories=False, enabled_toolsets=["file"])
    try:
        response = _chat_completion_capturing_headers(agent, client, {"model": "class:standard", "messages": []})
        agent._session_db, agent._session_db_created = MagicMock(), True
        agent.persistence = SimpleNamespace(read_only=False, usage=MagicMock(), sessions=MagicMock())
        record_response_usage(agent, response, messages=[], api_call_count=1, api_duration=.1,
                              compression_attempts=0, max_compression_attempts=3)
        (_, delta), _ = agent.persistence.usage.queue_usage.call_args
        assert delta.tokens.input_tokens == 1000
        assert delta.tokens.output_tokens == 100
        assert delta.route.model == model
        assert delta.route.billing_provider == provider
        assert delta.cost_status == status
        if status == "unknown":
            assert delta.estimated_cost_usd is None
        elif status == "included":
            assert delta.estimated_cost_usd == 0
            assert delta.route.billing_mode == "subscription_included"
        else:
            assert delta.estimated_cost_usd > 0
        assert agent.model == "class:standard" and agent.provider == "pool-llm"
    finally:
        agent.persistence = agent._session_db = None
        agent.close()
        client.close()
