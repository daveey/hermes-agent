"""Gateway diagnostics unwrap provider errors without changing retry policy."""

import json
from types import SimpleNamespace

import pytest

from agent.api_error_summary import ApiErrorSummaryMixin, extract_innermost_error
from agent.transports.codex import ResponsesApiTransport


@pytest.mark.parametrize("code", ["insufficient_quota", "rate_limit_exceeded"])
def test_recursively_unwraps_proxy_json_strings(code):
    upstream = {"error": {"message": "Provider quota exhausted", "code": code}}
    nested = json.dumps(upstream)
    for name in ("litellm.RateLimitError", "GatewayError", "ProxyError"):
        nested = json.dumps({"error": {"message": f"{name}: {nested}"}})
    result = extract_innermost_error(f"HTTP 429: {nested}")
    assert result == f"Provider quota exhausted ({code})"


@pytest.mark.parametrize("location", ["body", "response", "exception"])
def test_summary_unwraps_before_truncation_and_redacts(location):
    payload = {"error": {"message": "Quota exhausted Authorization: Bearer secret-provider-token",
                         "code": "insufficient_quota"}}
    wrapped = {"error": {"message": "litellm.ProxyError: " + "wrapper " * 100 + json.dumps(payload)}}
    error = RuntimeError(json.dumps(wrapped) if location == "exception" else "request failed")
    error.status_code = 429
    if location == "body":
        error.body = wrapped
    elif location == "response":
        error.response = SimpleNamespace(text=json.dumps(wrapped))
    summary = ApiErrorSummaryMixin._summarize_api_error(error)
    assert "HTTP 429" in summary
    assert "Quota exhausted" in summary
    assert "insufficient_quota" in summary
    assert "secret-provider-token" not in summary
    assert "litellm" not in summary
    assert error.status_code == 429


@pytest.mark.parametrize("body", ["", "plain error", "proxy: {broken JSON", "{\"request\": \"metadata\"}"])
def test_unstructured_or_malformed_input_is_preserved(body):
    assert extract_innermost_error(body) == body


@pytest.mark.parametrize("body", [
    'Invalid reasoning effort. Allowed values: ["low", "medium", "high"].',
    '"gpt-missing" is not available to your account.',
])
def test_json_looking_plaintext_is_not_mistaken_for_an_error_envelope(body):
    assert extract_innermost_error(body) == body


def test_scalar_error_identifier_does_not_mask_sibling_message():
    body = {"error": "rate_limit_exceeded", "message": "Too many requests. Retry in 30 seconds."}
    assert extract_innermost_error(json.dumps(body)) == body["message"]
    upstream = {"error": {"message": "Provider quota exhausted", "code": "insufficient_quota"}}
    body["message"] = "litellm.ProxyError: " + json.dumps(upstream)
    assert extract_innermost_error(json.dumps(body)) == "Provider quota exhausted (insufficient_quota)"


def test_nested_detail_and_json_string_are_unwrapped():
    payload = {"detail": {"error": {"message": "Too many requests", "code": "rate_limit_exceeded"}}}
    assert extract_innermost_error(json.dumps(json.dumps(payload))) == "Too many requests (rate_limit_exceeded)"


def test_summary_accepts_nested_body_without_top_level_message():
    error = RuntimeError("gateway failure")
    error.body = {"detail": {"error": {"message": "Quota exhausted", "code": "insufficient_quota"}}}
    assert ApiErrorSummaryMixin._summarize_api_error(error) == "Quota exhausted (insufficient_quota)"


@pytest.mark.parametrize("status", [429, 500, 503])
def test_diagnostic_unwrapping_does_not_change_transient_retry_verdict(status):
    from agent.error_classifier import classify_api_error

    error = RuntimeError("gateway failed")
    error.status_code = status
    error.body = {"error": {"message": "litellm.ProxyError: " + json.dumps({
        "error": {"message": "Try again later", "code": "rate_limit_exceeded" if status == 429 else "server_error"}
    })}}
    before = classify_api_error(error)
    ApiErrorSummaryMixin._summarize_api_error(error)
    after = classify_api_error(error)
    assert before.retryable and after.retryable
    assert before.reason == after.reason


def test_bounded_unwrapping_handles_deep_or_cyclic_error_bodies():
    body = {"error": {"message": "leaf"}}
    for _ in range(100):
        body = {"error": body}
    raw = json.dumps(body)
    assert isinstance(extract_innermost_error(raw), str)
    error = RuntimeError("gateway failure")
    error.body = {}
    error.body["error"] = error.body
    assert ApiErrorSummaryMixin._summarize_api_error(error) == "gateway failure"


def test_responses_cache_routing_attaches_session_header_and_preserves_other_headers():
    transport = ResponsesApiTransport()
    params = dict(model="gpt-5.4", tools=[], session_id="session-one",
                  base_url="https://gateway.example/v1",
                  request_overrides={"extra_headers": {"X-Gateway": "test"}})
    first = transport.build_kwargs(messages=[{"role": "user", "content": "Hello"}], **params)
    second = transport.build_kwargs(messages=[{"role": "user", "content": "Next turn"}], **params)
    assert first["prompt_cache_key"] == second["prompt_cache_key"]
    assert first["extra_headers"] == {"X-Gateway": "test", "session_id": "session-one"}
    other = transport.build_kwargs(messages=[], **{**params, "session_id": "session-two"})
    assert other["prompt_cache_key"] != first["prompt_cache_key"]
    assert other["extra_headers"]["session_id"] == "session-two"


def test_responses_opt_out_does_not_attach_routing_header(monkeypatch):
    from providers.base import ProviderProfile

    profile = ProviderProfile(name="no-cache", base_url="https://gateway.example/v1",
                              api_mode="codex_responses", responses_prompt_cache_key=False)
    monkeypatch.setattr("providers.profile_for_host", lambda *_a, **_kw: profile)
    kwargs = ResponsesApiTransport().build_kwargs(
        model="gpt-5.4", tools=[], messages=[], session_id="session-one", base_url=profile.base_url,
    )
    assert "prompt_cache_key" not in kwargs
    assert "session_id" not in kwargs.get("extra_headers", {})


def test_explicit_affinity_header_is_preserved_without_mutating_caller_headers():
    headers = {"Session_ID": "explicit-affinity"}
    kwargs = ResponsesApiTransport().build_kwargs(
        model="gpt-5.4", tools=[], messages=[], session_id="session-one",
        request_overrides={"extra_headers": headers},
    )
    assert kwargs["extra_headers"] == headers
    assert kwargs["extra_headers"] is not headers


def test_auxiliary_responses_affinity_uses_runtime_session():
    from agent.auxiliary_client import _CodexCompletionsAdapter, reset_runtime_main, set_runtime_main

    token = set_runtime_main("openai", "gpt-5.4", session_id="aux-session")
    try:
        adapter = _CodexCompletionsAdapter(SimpleNamespace(base_url="https://gateway.example/v1"), "gpt-5.4")
        kwargs, _, _ = adapter._build_responses_kwargs({"messages": [{"role": "user", "content": "Hello"}]})
        assert kwargs["prompt_cache_key"]
        assert kwargs["extra_headers"]["session_id"] == "aux-session"
    finally:
        reset_runtime_main(token)


def test_responses_session_affinity_reaches_sdk_wire():
    import httpx
    from openai import OpenAI

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"id": "resp_test", "object": "response", "output": []})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        client = OpenAI(api_key="test-only", base_url="https://gateway.example/v1", http_client=http_client)
        kwargs = ResponsesApiTransport().build_kwargs(
            model="gpt-5.4", tools=[], messages=[], session_id="wire-session", base_url=str(client.base_url),
        )
        client.responses.create(**kwargs)
    assert requests[0].headers["session_id"] == "wire-session"
    assert json.loads(requests[0].content)["prompt_cache_key"] == kwargs["prompt_cache_key"]


@pytest.mark.parametrize("enabled", [True, False])
def test_chat_completions_affinity_tracks_cache_routing_capability(enabled):
    from agent.transports.chat_completions import ChatCompletionsTransport

    kwargs = ChatCompletionsTransport().build_kwargs(
        model="gpt-5.4", messages=[{"role": "system", "content": "Stable instructions"},
                                  {"role": "user", "content": "Hello"}], tools=[],
        session_id="chat-session", base_url="https://gateway.example/v1", supports_prompt_cache_key=enabled,
    )
    assert bool(kwargs.get("prompt_cache_key")) is enabled
    assert (kwargs.get("extra_headers", {}).get("session_id") == "chat-session") is enabled
