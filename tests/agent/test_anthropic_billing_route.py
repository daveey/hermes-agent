"""Exercise served-route capture on Anthropic streams, not only OpenAI wire."""
from types import SimpleNamespace

import httpx
import pytest

from agent.served_usage_route import response_billing_route
from tests.agent.test_anthropic_stream_fallbacks import _Ctx, _minimax_sdk_stream, _anthropic_agent


def _stream(headers):
    stream = _minimax_sdk_stream()
    class RawStream:
        response = httpx.Response(200, headers=headers)

        def __iter__(self):
            return raw

    raw = stream._raw_stream
    stream._raw_stream = RawStream()
    return stream


HEADERS = {
    "x-hermes-llm-provider": "anthropic",
    "x-hermes-llm-billing": "subscription",
    "x-hermes-llm-model": "claude-sonnet-4-6",
}


def test_main_anthropic_stream_captures_resolved_route():
    agent = _anthropic_agent(lambda: _Ctx(_stream(HEADERS)), provider="pool-llm")
    final = agent._interruptible_streaming_api_call({"model": "class:standard", "messages": [], "max_tokens": 8})
    assert response_billing_route(SimpleNamespace(model="class:standard", provider="pool-llm", base_url="https://example.com"), final) == ("claude-sonnet-4-6", "anthropic", None)
    assert final.content[0].text == "hi"


@pytest.mark.parametrize("headers,expected", [(HEADERS, ("claude-sonnet-4-6", "anthropic", None)), ({}, ("MiniMax-M2", "pool-llm", "https://example.com"))])
def test_aux_anthropic_stream_captures_route_without_inventing_missing(headers, expected):
    from agent.anthropic_adapter import create_anthropic_message
    client = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: _Ctx(_stream(headers))))
    final = create_anthropic_message(client, {"model": "class:standard", "messages": [], "max_tokens": 8})
    assert response_billing_route(SimpleNamespace(model="class:standard", provider="pool-llm", base_url="https://example.com"), final) == expected


def test_pool_cancelled_anthropic_response_remains_none():
    from agent.chat_completion_headers import attach_pool_billing
    assert attach_pool_billing(SimpleNamespace(provider="pool-llm"), None, httpx.Response(200, headers=HEADERS)) is None
