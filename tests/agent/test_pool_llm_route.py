"""Tests for ``agent.pool_llm_route``: ``is_class_selector``, ``class:*`` routing via ``hermes-llm``,
auxiliary/compression ``class:fast`` routing, and transparent ``HERMES_LLM_URL`` provider routing."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.pool_llm_route import (
    CLASS_DEFAULT_CONTEXT_LENGTH,
    POOL_LLM_PROVIDERS,
    ensure_pool_llm_turn_runtime,
    is_class_selector,
    pool_llm_api_mode,
    resolve_pool_llm_runtime,
    should_route_via_pool_llm,
)
from hermes_cli import runtime_provider


@pytest.fixture
def mock_hermes_llm():
    """Local ThreadingHTTPServer speaking ``/v1/messages``, ``/v1/responses``, and ``/v1/chat/completions``."""
    seen: list[tuple[str, str | None, dict, dict[str, str]]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, body: dict, status: int = 200) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            auth = self.headers.get("x-api-key") or self.headers.get("Authorization")
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            seen.append((self.path, auth, body, hdrs))

            if self.path == "/v1/messages":
                if body.get("stream"):
                    chunks = [
                        (
                            "message_start",
                            {
                                "type": "message_start",
                                "message": {
                                    "id": "msg_hllm_1",
                                    "type": "message",
                                    "role": "assistant",
                                    "model": "claude-haiku-4-5",
                                    "content": [],
                                    "stop_reason": None,
                                    "stop_sequence": None,
                                    "usage": {"input_tokens": 11, "output_tokens": 0},
                                },
                            },
                        ),
                        (
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": 0,
                                "content_block": {"type": "text", "text": ""},
                            },
                        ),
                        (
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": 0,
                                "delta": {"type": "text_delta", "text": f"routed:{body.get('model')}"},
                            },
                        ),
                        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                        (
                            "message_delta",
                            {
                                "type": "message_delta",
                                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                "usage": {"output_tokens": 4},
                            },
                        ),
                        ("message_stop", {"type": "message_stop"}),
                    ]
                    payload = "".join(
                        f"event: {ev}\ndata: {json.dumps(data)}\n\n" for ev, data in chunks
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                return self._send(
                    {
                        "id": "msg_hllm_1",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-haiku-4-5",
                        "content": [{"type": "text", "text": f"routed:{body.get('model')}"}],
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 11, "output_tokens": 4},
                    }
                )

            if self.path == "/v1/responses":
                if body.get("stream"):
                    resp_obj = {
                        "id": "resp_hllm_1",
                        "object": "response",
                        "created_at": 0,
                        "status": "completed",
                        "model": body.get("model"),
                        "output": [
                            {
                                "id": "msg_out_1",
                                "type": "message",
                                "status": "completed",
                                "role": "assistant",
                                "content": [
                                    {"type": "output_text", "text": f"routed:{body.get('model')}", "annotations": []}
                                ],
                            }
                        ],
                        "usage": {"input_tokens": 9, "output_tokens": 3, "total_tokens": 12},
                    }
                    events = [
                        ("response.created", {"type": "response.created", "response": {**resp_obj, "status": "in_progress", "output": []}}),
                        ("response.output_text.delta", {"type": "response.output_text.delta", "item_id": "msg_out_1", "output_index": 0, "content_index": 0, "delta": f"routed:{body.get('model')}"}),
                        ("response.completed", {"type": "response.completed", "response": resp_obj}),
                    ]
                    payload = "".join(
                        f"event: {ev}\ndata: {json.dumps(data)}\n\n" for ev, data in events
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                return self._send(
                    {
                        "id": "resp_hllm_1",
                        "object": "response",
                        "created_at": 0,
                        "status": "completed",
                        "model": body.get("model"),
                        "output": [
                            {
                                "id": "msg_out_1",
                                "type": "message",
                                "status": "completed",
                                "role": "assistant",
                                "content": [
                                    {"type": "output_text", "text": f"routed:{body.get('model')}", "annotations": []}
                                ],
                            }
                        ],
                        "usage": {"input_tokens": 9, "output_tokens": 3, "total_tokens": 12},
                    }
                )

            if self.path == "/v1/chat/completions":
                return self._send(
                    {
                        "id": "chat_hllm_1",
                        "object": "chat.completion",
                        "created": 0,
                        "model": body.get("model"),
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": f"routed:{body.get('model')}"},
                            }
                        ],
                        "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9},
                    }
                )

            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    finally:
        srv.shutdown()
        srv.server_close()


def test_legacy_class_routing_package_is_retired():
    assert importlib.util.find_spec("agent.class_routing") is None


@pytest.mark.parametrize("provider,model,url,env", [
    ("openrouter", "z-ai/glm-5.2", None, {}),
    ("auto", "class:standard", None, {"HERMES_LLM_BYPASS": "1"}),
    ("pool-llm", "class:standard", "http://example.com/v1", {}),
    ("pool-llm", "class:carbon", None, {}),
])
def test_managed_subscription_policy_rejects_escape(provider, model, url, env):
    cfg = {"model_routing": {"enabled": True, "enforce_subscription_only": True}}
    with pytest.raises(ValueError, match="subscription"):
        should_route_via_pool_llm(provider, model, explicit_base_url=url, config=cfg, env=env)
    with pytest.raises(ValueError, match="subscription"):
        ensure_pool_llm_turn_runtime(model, {"provider": provider, "base_url": url}, cfg, env)


def test_managed_subscription_policy_routes_without_env_and_rejects_disabled():
    cfg = {"model_routing": {"enabled": True, "enforce_subscription_only": True}}
    assert should_route_via_pool_llm("anthropic", "auto", config=cfg, env={})
    cfg["model_routing"]["enabled"] = False
    with pytest.raises(ValueError, match="subscription"):
        should_route_via_pool_llm("pool-llm", "class:standard", config=cfg, env={})


def test_managed_aux_and_child_overrides_cannot_skip_guard(monkeypatch):
    from agent.pool_llm_route import aux_should_route_via_pool_llm, resolve_child_pool_llm_route
    cfg = {"model_routing": {"enabled": True, "enforce_subscription_only": True}}
    monkeypatch.setattr("agent.pool_llm_route._safe_load_effective_config", lambda: cfg)
    with pytest.raises(ValueError, match="subscription"):
        aux_should_route_via_pool_llm("openrouter", "z-ai/glm-5.2")
    with pytest.raises(ValueError, match="subscription"):
        resolve_child_pool_llm_route(
            SimpleNamespace(provider="pool-llm"), "custom", "class:standard", "http://example.com",
            None, None, "http://example.com", None, None, None,
        )


def test_managed_request_fence_covers_init_switch_and_final_request(monkeypatch, mock_hermes_llm):
    from agent.pool_llm_route import switch_model_pool_llm_inputs
    from agent.turn_api_request import build_api_request
    from agent.turn_context import _PER_TURN_RESET_STATE
    from run_agent import AIAgent

    base, seen = mock_hermes_llm
    cfg = {"model_routing": {"enabled": True, "enforce_subscription_only": True},
           "hermes_llm": {"base_url": base}}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    with patch("tools.schemas.get_tool_definitions", return_value=[]), \
         patch("tools.schemas.check_toolset_requirements", return_value={}):
        agent = AIAgent(model="class:standard", provider="auto", quiet_mode=True,
                        skip_memory=True, skip_context_files=True)
        with pytest.raises(ValueError, match="subscription"):
            AIAgent(model="z-ai/glm-5.2", provider="openrouter", quiet_mode=True)
    assert agent.provider == "pool-llm"
    for model, provider, url in (("class:carbon", "pool-llm", base),
                                 ("class:standard", "pool-llm", "http://example.com")):
        with pytest.raises(ValueError, match="subscription"):
            switch_model_pool_llm_inputs(model, provider, "key", url, "anthropic_messages")
    for name, value in _PER_TURN_RESET_STATE:
        setattr(agent, name, value)
    messages = [{"role": "user", "content": "hello"}]
    warmed = []
    monkeypatch.setattr("agent.turn_api_request.start_in_flight_prompt_cache_warming",
                        lambda *_args: warmed.append(True))

    def build():
        return build_api_request(
            agent, api_messages=messages, _moa_prepared_request=None, tools_for_api=[],
            system_message="", messages=messages, original_user_message="hello", approx_tokens=0,
            total_chars=0, retry_count=0, api_call_count=1, api_request_id="request-test",
            api_start_time=0.0, effective_task_id="test", turn_id="turn-test",
        )

    assert build().api_kwargs["model"] == "class:standard"
    assert warmed == [True]
    # Exercise the real assembly boundary after middleware/hooks, not only the helper.
    def mutate(_agent, request, *_args, **_kwargs):
        request["model"] = "gemini-4-carbon"
    monkeypatch.setattr("agent.turn_api_request._fire_pre_api_request_hook", mutate)
    with pytest.raises(ValueError, match="subscription"):
        build()
    monkeypatch.setattr("agent.turn_api_request._fire_pre_api_request_hook", lambda *_a, **_k: None)
    agent.provider = "openrouter"
    with pytest.raises(ValueError, match="subscription"):
        build()
    assert seen == []
    assert warmed == [True]


def test_is_class_selector():
    for selector in ("auto", "AUTO", " auto ", "class:fast", "class:standard", "class:deep", " CLASS:FAST "):
        assert is_class_selector(selector) is True, selector
    for non_selector in ("claude-opus-4-7", "gpt-5.4", "openrouter/auto", "gemini-3.8-flash", "", "   ", None, 42):
        assert is_class_selector(non_selector) is False, non_selector


@pytest.mark.parametrize(
    "legacy_provider,target_model,expected_mode,expected_suffix",
    [
        ("openai-codex", "gpt-5.4", "codex_responses", "/v1"),
        ("anthropic", "claude-opus-4-7", "anthropic_messages", ""),
        ("gemini", "gemini-3.8-pro", "chat_completions", "/v1"),
        ("openrouter", "openrouter/deepseek/deepseek-r1", "chat_completions", "/v1"),
        ("auto", "class:deep", "anthropic_messages", ""),
        ("openai", "gpt-6.1-sol", "codex_responses", "/v1"),
    ],
)
def test_transparent_hermes_llm_url_routes_all_providers(
    monkeypatch, mock_hermes_llm, legacy_provider, target_model, expected_mode, expected_suffix
):
    base, _ = mock_hermes_llm
    monkeypatch.setenv("HERMES_LLM_URL", base)
    monkeypatch.setenv("HERMES_LLM_TOKEN", "hllm_worker_tok")
    monkeypatch.delenv("HERMES_LLM_BYPASS", raising=False)
    monkeypatch.setattr(runtime_provider, "load_config", lambda: {"model": {"provider": legacy_provider, "default": target_model}})

    rt = runtime_provider.resolve_runtime_provider(requested=legacy_provider, target_model=target_model)
    assert rt["provider"] == "pool-llm"
    assert rt["requested_provider"] == "pool-llm"
    assert rt["api_mode"] == expected_mode
    assert rt["base_url"] == base + expected_suffix
    assert rt["api_key"] == "hllm_worker_tok"


def test_bypass_and_non_pool_explicit_base_url_stay_intact(monkeypatch):
    # 1. Explicit custom --base-url aimed at a mock server is NOT hijacked even when HERMES_LLM_URL is set.
    env = {"HERMES_LLM_URL": "http://127.0.0.1:8765"}
    assert (
        should_route_via_pool_llm(
            "openai-codex",
            "gpt-5.4",
            explicit_base_url="http://127.0.0.1:54321/v1",
            env=env,
        )
        is False
    )
    # Matching HERMES_LLM_URL still routes via pool-llm.
    assert (
        should_route_via_pool_llm(
            "openai-codex",
            "gpt-5.4",
            explicit_base_url="http://127.0.0.1:8765/v1",
            env=env,
        )
        is True
    )
    # 2. HERMES_LLM_BYPASS=1 disables transparent takeover for non-pool providers.
    bypass_env = {"HERMES_LLM_URL": "http://127.0.0.1:8765", "HERMES_LLM_BYPASS": "1"}
    assert should_route_via_pool_llm("anthropic", "claude-sonnet-4-5", env=bypass_env) is False
    assert should_route_via_pool_llm("auto", "class:deep", env=bypass_env) is False
    # Explicit provider="pool-llm" still works when requested directly.
    assert should_route_via_pool_llm("pool-llm", "claude-sonnet-4-5", env=bypass_env) is True


def test_class_selectors_route_to_pool_llm_without_hermes_llm_url(monkeypatch, mock_hermes_llm):
    pytest.importorskip("anthropic")
    from run_agent import AIAgent

    base, seen = mock_hermes_llm
    for var in ("HERMES_LLM_URL", "HERMES_LLM_BASE_URL", "HERMES_POOL_LLM_BASE_URL", "HERMES_POOL_LLM_URL", "HERMES_LLM_BYPASS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_LLM_TOKEN", "hllm_class_tok")
    cfg = {"model": {"provider": "auto", "default": "class:deep"}, "hermes_llm": {"base_url": base}}
    monkeypatch.setattr(runtime_provider, "load_config", lambda: cfg)

    rt = runtime_provider.resolve_runtime_provider(requested="auto", target_model="class:deep")
    assert (rt["provider"], rt["api_mode"], rt["base_url"], rt["api_key"]) == (
        "pool-llm",
        "anthropic_messages",
        base,
        "hllm_class_tok",
    )

    with (
        patch("hermes_cli.config.load_config_readonly", return_value=cfg),
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
    ):
        # Direct AIAgent(model="class:deep", provider="openai-codex") also redirects cleanly onto pool-llm.
        agent = AIAgent(
            model="class:deep",
            provider="openai-codex",
            session_id="sess-class-direct",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        assert agent.provider == "pool-llm"
        assert agent.api_mode == "anthropic_messages"
        assert agent.base_url == base
        assert agent.context_compressor.context_length == CLASS_DEFAULT_CONTEXT_LENGTH

        reply = agent._anthropic_client.messages.create(
            model=agent.model,
            max_tokens=16,
            messages=[{"role": "user", "content": "ping"}],
        )
        assert reply.content[0].text == "routed:class:deep"
        path, auth, body, hdrs = seen[-1]
        assert (path, auth, body["model"]) == ("/v1/messages", "hllm_class_tok", "class:deep")
        assert hdrs["x-hermes-session-id"] == "sess-class-direct"


def test_gateway_subagent_and_cron_class_routing(tmp_path, monkeypatch, mock_hermes_llm):
    from agent.subagents.config import _resolve_child_runtime
    from cron import scheduler as cron_sched
    from cron.scheduler_preflight import _preflight_check_provider_key
    from gateway.session_cli_turn import one_turn_runtime
    from gateway.session_policy import build_policy
    from gateway.session_worker_construct import route_runtime

    base, _ = mock_hermes_llm
    monkeypatch.setenv("HERMES_LLM_URL", base)
    monkeypatch.setenv("HERMES_LLM_TOKEN", "hllm_gw_tok")

    # 1. Gateway launch policy drops replaced concrete provider pins and freezes pool-llm.
    old_cfg = {
        "model": {
            "default": "old-model",
            "provider": "openrouter",
            "base_url": "https://old.invalid/v1",
            "api_mode": "chat_completions",
            "key_env": "OLD_KEY",
        },
        "hermes_llm": {"base_url": base},
    }
    policy = build_policy({"cwd": str(tmp_path), "model": "class:standard"}, old_cfg, profile_terminal=False)
    frozen = policy.config()
    assert frozen["model"]["provider"] == "pool-llm"
    assert "base_url" not in frozen["model"]
    gw_rt, fb = route_runtime(policy, frozen, policy.model, None)
    assert fb is None
    assert (gw_rt["provider"], gw_rt["api_mode"], gw_rt["base_url"]) == ("pool-llm", "anthropic_messages", base)

    # 2. Gateway one-turn override (/model --once class:fast) and ensure_pool_llm_turn_runtime cross-wire switch.
    ot_model, ot_rt = one_turn_runtime({"model": "class:fast"}, "gpt-5.4", gw_rt, frozen)
    assert ot_model == "class:fast" and ot_rt["provider"] == "pool-llm" and ot_rt["base_url"] == base
    _, codex_rt = ensure_pool_llm_turn_runtime("gpt-6.1-sol", ot_rt, frozen)
    assert (codex_rt["api_mode"], codex_rt["base_url"]) == ("codex_responses", base + "/v1")
    _, anth_rt = ensure_pool_llm_turn_runtime("class:deep", codex_rt, frozen)
    assert (anth_rt["api_mode"], anth_rt["base_url"]) == ("anthropic_messages", base)

    # 3. Subagent delegation: parent on pool-llm codex_responses (gpt-6.1-sol, <base>/v1) -> child on class:fast
    # re-derives anthropic_messages and normalizes base_url back to <base>.
    parent = SimpleNamespace(
        model="gpt-6.1-sol",
        provider="pool-llm",
        requested_provider="pool-llm",
        base_url=base + "/v1",
        api_key="hllm_gw_tok",
        api_mode="codex_responses",
        _client_kwargs={"base_url": base + "/v1", "api_key": "hllm_gw_tok"},
        client=None,
        capabilities={},
        acp_command=None,
        acp_args=[],
        _fallback_chain=[],
        openrouter_min_coding_score=None,
        max_tokens=4096,
    )
    child_kw = _resolve_child_runtime(
        parent,
        {},
        "hllm_gw_tok",
        model="class:fast",
        override_provider=None,
        override_base_url=None,
        override_api_key=None,
        override_api_mode=None,
        override_acp_command=None,
        override_acp_args=None,
    )
    assert (child_kw["provider"], child_kw["api_mode"], child_kw["base_url"]) == (
        "pool-llm",
        "anthropic_messages",
        base,
    )

    # 4. Cron preflight + runtime resolution for class:fast.
    job = {"id": "job-fast", "model": "class:fast"}
    assert _preflight_check_provider_key(job, frozen) is None
    jc = SimpleNamespace(model="class:fast", cron_default_provider=None, cfg=frozen, model_cfg=frozen["model"])
    cron_rt, cron_model = cron_sched._resolve_job_runtime(job, "job-fast", jc)
    assert cron_model == "class:fast"
    assert (cron_rt["provider"], cron_rt["api_mode"], cron_rt["base_url"]) == ("pool-llm", "anthropic_messages", base)


def test_auxiliary_and_compression_class_fast_via_hermes_llm(monkeypatch, mock_hermes_llm):
    pytest.importorskip("anthropic")
    pytest.importorskip("openai")
    from agent import auxiliary_client as aux
    from agent.conversation_compression import check_compression_model_feasibility

    base, seen = mock_hermes_llm
    aux._client_cache.clear()
    monkeypatch.setenv("HERMES_LLM_URL", base)
    monkeypatch.setenv("HERMES_LLM_TOKEN", "hllm_aux_tok")
    monkeypatch.setenv("HERMES_LANE", "hermes")

    cfg = {
        "model": {"provider": "pool-llm", "default": "class:deep"},
        "hermes_llm": {"base_url": base},
        "auxiliary": {"compression": {"model": "class:fast"}},
    }
    monkeypatch.setattr("hermes_cli.config_effective.load_user_config_effective", lambda: cfg)
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda task: cfg["auxiliary"].get(task, {}))

    # 1. get_text_auxiliary_client + check_compression_model_feasibility resolve class:fast cleanly (200K window).
    comp_client, comp_model = aux.get_text_auxiliary_client(
        "compression", main_runtime={"provider": "pool-llm", "model": "class:deep", "session_id": "sess-comp-1"}
    )
    assert comp_client is not None and comp_model == "class:fast"

    warnings_emitted: list[str] = []
    fake_agent = SimpleNamespace(
        model="class:deep",
        provider="pool-llm",
        base_url=base,
        compression_enabled=True,
        context_compressor=SimpleNamespace(context_length=200_000, threshold_tokens=150_000),
        _current_main_runtime=lambda: {"provider": "pool-llm", "model": "class:deep", "session_id": "sess-comp-1"},
        _emit_warning=warnings_emitted.append,
        _last_feasibility_notice=None,
        _compression_warning=None,
    )
    check_compression_model_feasibility(fake_agent)
    assert warnings_emitted == []

    # 2. Synchronous call_llm with class:fast hits /v1/messages on hermes-llm with X-Hermes-* attribution headers.
    route_info: dict[str, str] = {}
    sync_resp = aux.call_llm(
        "compression",
        model="class:fast",
        main_runtime={"provider": "pool-llm", "model": "class:deep", "session_id": "sess-comp-sync"},
        messages=[{"role": "user", "content": "summarize turn"}],
        max_tokens=32,
        route_info=route_info,
    )
    assert aux.extract_content_or_reasoning(sync_resp) == "routed:class:fast"
    path, auth, body, hdrs = seen[-1]
    assert (path, auth, body["model"]) == ("/v1/messages", "hllm_aux_tok", "class:fast")
    assert hdrs["x-hermes-lane"] == "hermes"

    # 3. Asynchronous async_call_llm with class:fast and codex model (gpt-6.1-sol) both hit hermes-llm.
    async_resp = asyncio.run(
        aux.async_call_llm(
            "title_generation",
            model="class:fast",
            main_runtime={"provider": "pool-llm", "model": "class:deep", "session_id": "sess-title-async"},
            messages=[{"role": "user", "content": "name this session"}],
            max_tokens=16,
        )
    )
    assert aux.extract_content_or_reasoning(async_resp) == "routed:class:fast"
    assert seen[-1][0] == "/v1/messages"

    codex_aux_resp = aux.call_llm(
        "title_generation",
        provider="openai-codex",
        model="gpt-6.1-sol",
        messages=[{"role": "user", "content": "codex via hermes-llm"}],
        max_tokens=16,
    )
    assert aux.extract_content_or_reasoning(codex_aux_resp) == "routed:gpt-6.1-sol"
    assert seen[-1][0] == "/v1/responses"

    # 4. Vision auxiliary resolution also routes class:fast / HERMES_LLM_URL through pool-llm.
    v_prov, v_client, v_model = aux.resolve_vision_provider_client(model="class:fast")
    assert v_prov == "pool-llm" and v_client is not None and v_model == "class:fast"


def test_pytest_env_filter_and_real_home_token_file_isolation(tmp_path, monkeypatch):
    import os
    from agent.pool_llm_route import _read_token_file
    from tests._fixtures import env_filter

    assert env_filter._looks_like_credential("HERMES_LLM_TOKEN_FILE") is True
    expected_behavioral = {
        "HERMES_LLM_URL",
        "HERMES_LLM_BASE_URL",
        "HERMES_POOL_LLM_BASE_URL",
        "HERMES_POOL_LLM_URL",
        "HERMES_LLM_BYPASS",
        "HERMES_WORKLOAD",
        "HERMES_LANE",
        "HERMES_SESSION_ID",
        "HERMES_CARD_ID",
        "HERMES_CONTROL_PLANE_CARD_ID",
        "HERMES_RUN_ID",
        "HERMES_CONTROL_PLANE_RUN_ID",
        "HERMES_KANBAN_WORKER_TASK",
        "HERMES_WORKER_CARD_ROLE",
        "HERMES_HOST",
    }
    assert expected_behavioral.issubset(env_filter._HERMES_BEHAVIORAL_VARS)

    # Even when HERMES_LLM_TOKEN_FILE is explicitly set in os.environ pointing at real ~/.config/hermes-llm/token,
    # _read_token_file(os.environ) blocks it under pytest while allowing non-real-home tmp_path token files.
    fake_real_home = tmp_path / "real_os_home"
    real_tok = fake_real_home / ".config" / "hermes-llm" / "token"
    real_tok.parent.mkdir(parents=True)
    real_tok.write_text("leaked-real-home-token\n", encoding="utf-8")

    sandbox_tok = tmp_path / "sandbox_token"
    sandbox_tok.write_text("allowed-sandbox-token\n", encoding="utf-8")

    with patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir=str(fake_real_home))):
        monkeypatch.setenv("HERMES_LLM_TOKEN_FILE", str(real_tok))
        assert _read_token_file(os.environ) == ""

        monkeypatch.setenv("HERMES_LLM_TOKEN_FILE", str(sandbox_tok))
        assert _read_token_file(os.environ) == "allowed-sandbox-token"


def test_cross_provider_model_switch_validation_and_live_agent_switch(monkeypatch, mock_hermes_llm):
    pytest.importorskip("anthropic")
    pytest.importorskip("openai")
    from gateway.session_cli_turn import one_turn_runtime
    from hermes_cli.model_switch import switch_model
    from hermes_cli.models_validate import validate_requested_model
    from hermes_cli.providers import get_provider, normalize_provider
    from run_agent import AIAgent

    base, seen = mock_hermes_llm
    tailscale_url = "http://100.104.201.88:8765"

    # 1. Provider registry & aliases recognize pool-llm / hermes-llm.
    assert get_provider("pool-llm") is not None
    for alias in ("pool-llm", "pool_llm", "poolllm", "hermes-llm", "hermes_llm"):
        assert normalize_provider(alias) == "pool-llm"

    # 2. validate_requested_model accepts class:* / auto and soft-accepts unlisted concrete models on all 3 wires.
    for selector in ("class:fast", "class:deep", "auto"):
        verdict = validate_requested_model(selector, "pool-llm", base_url=tailscale_url)
        assert verdict["accepted"] is True and verdict["recognized"] is True

    with patch("hermes_cli.models.probe_api_models", return_value={"models": ["claude-haiku-4-5"], "probed_url": tailscale_url + "/v1/models"}):
        unlisted_codex = validate_requested_model(
            "gpt-6.1-sol", "pool-llm", base_url=tailscale_url + "/v1", api_mode="codex_responses"
        )
        assert unlisted_codex["accepted"] is True and unlisted_codex["persist"] is True

    with patch("hermes_cli.models.probe_api_models", return_value={"models": None, "probed_url": tailscale_url + "/v1/models"}):
        for model_id, mode in (
            ("gpt-6.1-sol", "codex_responses"),
            ("claude-sonnet-4-5", "anthropic_messages"),
            ("gemini-3.8-pro", "chat_completions"),
        ):
            offline_verdict = validate_requested_model(model_id, "pool-llm", base_url=tailscale_url, api_mode=mode)
            assert offline_verdict["accepted"] is True and offline_verdict["persist"] is True

    # 3. Non-loopback Tailscale router (100.104.201.88:8765): /model switches stay on pool-llm and normalize /v1 <-> root
    # without detect_provider_for_model overwriting target_provider to "anthropic" (which caused /v1/v1/messages).
    for var in ("HERMES_LLM_URL", "HERMES_LLM_BASE_URL", "HERMES_POOL_LLM_BASE_URL", "HERMES_POOL_LLM_URL", "HERMES_LLM_BYPASS"):
        monkeypatch.delenv(var, raising=False)
    empty_cfg: dict = {"model": {}}
    monkeypatch.setattr(runtime_provider, "load_config", lambda: empty_cfg)
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: empty_cfg)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: empty_cfg)

    with patch("hermes_cli.models.probe_api_models", return_value={"models": None, "probed_url": tailscale_url + "/v1/models"}):
        sw_claude = switch_model(
            raw_input="claude-sonnet-4-5",
            current_provider="pool-llm",
            current_model="gpt-6.1-sol",
            current_base_url=tailscale_url + "/v1",
            current_api_key="hllm_ts_tok",
        )
        assert sw_claude.success, sw_claude.error_message
        assert sw_claude.target_provider == "pool-llm"
        assert sw_claude.api_mode == "anthropic_messages"
        assert sw_claude.base_url == tailscale_url
        assert sw_claude.api_key == "hllm_ts_tok"

        sw_codex = switch_model(
            raw_input="gpt-6.1-sol",
            current_provider="pool-llm",
            current_model="claude-sonnet-4-5",
            current_base_url=tailscale_url,
            current_api_key="hllm_ts_tok",
        )
        assert sw_codex.success, sw_codex.error_message
        assert sw_codex.target_provider == "pool-llm"
        assert sw_codex.api_mode == "codex_responses"
        assert sw_codex.base_url == tailscale_url + "/v1"

        sw_explicit = switch_model(
            raw_input="gpt-6.1-sol",
            current_provider="openai-codex",
            current_model="gpt-5.4",
            explicit_provider="pool-llm",
        )
        assert sw_explicit.success, sw_explicit.error_message
        assert sw_explicit.target_provider == "pool-llm"
        assert sw_explicit.api_mode == "codex_responses"

        sw_class = switch_model(
            raw_input="class:fast",
            current_provider="openai-codex",
            current_model="gpt-5.4",
        )
        assert sw_class.success, sw_class.error_message
        assert (sw_class.target_provider, sw_class.new_model, sw_class.api_mode) == (
            "pool-llm",
            "class:fast",
            "anthropic_messages",
        )

        # Gateway one_turn_runtime normalizes base_url on same-provider pool-llm cross-wire overrides.
        ot_model, ot_rt = one_turn_runtime(
            {"model": "gpt-6.1-sol"},
            "claude-sonnet-4-5",
            {"provider": "pool-llm", "base_url": tailscale_url, "api_key": "hllm_ts_tok", "api_mode": "anthropic_messages"},
            empty_cfg,
        )
        assert (ot_model, ot_rt["provider"], ot_rt["api_mode"], ot_rt["base_url"]) == (
            "gpt-6.1-sol",
            "pool-llm",
            "codex_responses",
            tailscale_url + "/v1",
        )
        ot_model_back, ot_rt_back = one_turn_runtime(
            {"model": "claude-sonnet-4-5"},
            "gpt-6.1-sol",
            ot_rt,
            empty_cfg,
        )
        assert (ot_model_back, ot_rt_back["provider"], ot_rt_back["api_mode"], ot_rt_back["base_url"]) == (
            "claude-sonnet-4-5",
            "pool-llm",
            "anthropic_messages",
            tailscale_url,
        )

    # 4. Under HERMES_LLM_URL, both CLI switch_model and live AIAgent.switch_model(..., "anthropic", base_url="https://api.anthropic.com")
    # route through pool-llm, while non-pool explicit mock base_urls stay untouched.
    monkeypatch.setenv("HERMES_LLM_URL", base)
    monkeypatch.setenv("HERMES_LLM_TOKEN", "hllm_live_sw_tok")

    with patch("hermes_cli.models.probe_api_models", return_value={"models": None, "probed_url": base + "/v1/models"}):
        sw_under_env = switch_model(
            raw_input="claude-sonnet-4-5",
            current_provider="openai-codex",
            current_model="gpt-5.4",
        )
        assert sw_under_env.success, sw_under_env.error_message
        assert (sw_under_env.target_provider, sw_under_env.base_url, sw_under_env.api_mode) == (
            "pool-llm",
            base,
            "anthropic_messages",
        )

    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
    ):
        agent = AIAgent(
            provider="openai-codex",
            model="gpt-6.1-sol",
            session_id="sess-live-switch",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        assert (agent.provider, agent.api_mode, agent.base_url) == ("pool-llm", "codex_responses", base + "/v1")

        agent.switch_model("claude-sonnet-4-5", "anthropic", api_key="sk-ant-unused", base_url="https://api.anthropic.com")
        assert (agent.provider, agent.api_mode, agent.base_url) == ("pool-llm", "anthropic_messages", base)
        reply = agent._anthropic_client.messages.create(
            model="claude-sonnet-4-5",
            max_tokens=8,
            messages=[{"role": "user", "content": "ping"}],
        )
        assert reply.content[0].text == "routed:claude-sonnet-4-5"
        assert seen[-1][:2] == ("/v1/messages", "hllm_live_sw_tok")

        # Explicit non-pool mock server base_url is NOT hijacked by HERMES_LLM_URL.
        mock_url = "http://127.0.0.1:54321/v1"
        agent.switch_model("gpt-4o-mini", "custom", api_key="mock-key", base_url=mock_url, api_mode="chat_completions")
        assert agent.provider == "custom"
        assert agent.base_url == mock_url


def test_subagent_child_pool_llm_config_non_pool_override_and_api_mode_rederivation(monkeypatch):
    from agent.subagents.config import _resolve_child_runtime, _resolve_delegation_credentials

    for var in ("HERMES_LLM_URL", "HERMES_LLM_BASE_URL", "HERMES_POOL_LLM_BASE_URL", "HERMES_POOL_LLM_URL", "HERMES_LLM_BYPASS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_LLM_TOKEN", "hllm_sub_tok")

    router_url = "http://100.104.201.88:8765"
    cfg = {
        "model": {"provider": "pool-llm", "default": "claude-sonnet-4-5"},
        "hermes_llm": {"base_url": router_url},
    }
    monkeypatch.setattr("hermes_cli.config_effective.load_user_config_effective", lambda: cfg)
    monkeypatch.setattr(runtime_provider, "load_config", lambda: cfg)

    parent = SimpleNamespace(
        model="claude-sonnet-4-5",
        provider="pool-llm",
        requested_provider="pool-llm",
        base_url=router_url,
        _anthropic_base_url=router_url,
        api_key="hllm_sub_tok",
        api_mode="anthropic_messages",
        _client_kwargs={},
        client=None,
        capabilities={},
        acp_command=None,
        acp_args=[],
        _fallback_chain=[],
        openrouter_min_coding_score=None,
        max_tokens=4096,
        request_overrides=None,
    )

    # 1. Explicit non-pool delegation.base_url without delegation.provider falls back to "custom", not parent's "pool-llm".
    non_pool_child = _resolve_child_runtime(
        parent,
        {"base_url": "http://127.0.0.1:59999/v1"},
        "hllm_sub_tok",
        model="local-qwen",
        override_provider=None,
        override_base_url="http://127.0.0.1:59999/v1",
        override_api_key="local-key",
        override_api_mode="chat_completions",
        override_acp_command=None,
        override_acp_args=None,
    )
    assert non_pool_child["provider"] == "custom"
    assert non_pool_child["base_url"] == "http://127.0.0.1:59999/v1"
    assert non_pool_child["api_mode"] == "chat_completions"

    # 2. Pre-derived creds["api_mode"] ("anthropic_messages" before per-task model was known) is re-derived
    # for per-task model="gpt-6.1-sol" -> "codex_responses" + "<router>/v1".
    deleg_cfg = {"provider": "pool-llm"}
    creds = _resolve_delegation_credentials(deleg_cfg, parent)
    assert creds["api_mode"] == "anthropic_messages"  # computed before per-task model="gpt-6.1-sol" was known

    codex_child = _resolve_child_runtime(
        parent,
        deleg_cfg,
        "hllm_sub_tok",
        model="gpt-6.1-sol",
        override_provider=creds["provider"],
        override_base_url=creds["base_url"],
        override_api_key=creds["api_key"],
        override_api_mode=creds["api_mode"],
        override_acp_command=creds["command"],
        override_acp_args=creds["args"],
        routing_cfg=deleg_cfg,
    )
    assert (codex_child["provider"], codex_child["api_mode"], codex_child["base_url"]) == (
        "pool-llm",
        "codex_responses",
        router_url + "/v1",
    )

    # 3. Explicit user-configured delegation.api_mode IS honored.
    pinned_mode_cfg = {"provider": "pool-llm", "api_mode": "chat_completions"}
    pinned_child = _resolve_child_runtime(
        parent,
        pinned_mode_cfg,
        "hllm_sub_tok",
        model="gpt-6.1-sol",
        override_provider="pool-llm",
        override_base_url=router_url + "/v1",
        override_api_key="hllm_sub_tok",
        override_api_mode="chat_completions",
        override_acp_command=None,
        override_acp_args=[],
        routing_cfg=pinned_mode_cfg,
    )
    assert (pinned_child["api_mode"], pinned_child["base_url"]) == ("chat_completions", router_url + "/v1")

    # 4. Non-pool parent + class:fast child reads hermes_llm.base_url from effective config even without HERMES_LLM_URL.
    non_pool_parent = SimpleNamespace(**{**parent.__dict__, "provider": "anthropic", "requested_provider": "anthropic", "base_url": "https://api.anthropic.com"})
    class_child = _resolve_child_runtime(
        non_pool_parent,
        {},
        "sk-ant",
        model="class:fast",
        override_provider=None,
        override_base_url=None,
        override_api_key=None,
        override_api_mode=None,
        override_acp_command=None,
        override_acp_args=None,
    )
    assert (class_child["provider"], class_child["api_mode"], class_child["base_url"]) == (
        "pool-llm",
        "anthropic_messages",
        router_url,
    )


def test_aux_session_id_cache_isolation_main_runtime_model_and_moa_auto_sentinel(monkeypatch, mock_hermes_llm):
    pytest.importorskip("anthropic")
    pytest.importorskip("openai")
    from agent import auxiliary_client as aux

    # 1. MoA "auto" sentinel: bare target_model="auto" on a concrete vendor provider WITHOUT HERMES_LLM_URL
    # or hermes_llm.base_url does NOT hijack onto pool-llm, whereas class:* and provider="auto"/config router DO.
    assert should_route_via_pool_llm("anthropic", "auto", config={}, env={}) is False
    assert should_route_via_pool_llm("openrouter", "auto", config={}, env={}) is False
    assert should_route_via_pool_llm("anthropic", "class:fast", config={}, env={}) is True
    assert should_route_via_pool_llm("auto", "auto", config={}, env={}) is True
    assert (
        should_route_via_pool_llm(
            "anthropic",
            "auto",
            config={"hermes_llm": {"base_url": "http://127.0.0.1:8765"}},
            env={},
        )
        is True
    )

    # 2. Multiplexed gateway sessions ("sess-A" vs "sess-B") get isolated cached clients and send distinct
    # X-Hermes-Session-Id headers on both auto and explicit pool-llm aux paths.
    base, seen = mock_hermes_llm
    aux.shutdown_cached_clients()
    monkeypatch.setenv("HERMES_LLM_URL", base)
    monkeypatch.setenv("HERMES_LLM_TOKEN", "hllm_mux_tok")
    cfg = {"model": {"provider": "pool-llm", "default": "claude-sonnet-4-5"}, "hermes_llm": {"base_url": base}, "auxiliary": {}}
    monkeypatch.setattr("hermes_cli.config_effective.load_user_config_effective", lambda: cfg)
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda task: {})

    for sid in ("sess-mux-A", "sess-mux-B"):
        resp = aux.call_llm(
            "compression",
            model="class:fast",
            main_runtime={"provider": "pool-llm", "model": "class:deep", "session_id": sid},
            messages=[{"role": "user", "content": f"compress {sid}"}],
            max_tokens=16,
        )
        assert aux.extract_content_or_reasoning(resp) == "routed:class:fast"
        assert seen[-1][3]["x-hermes-session-id"] == sid

    # 3. Non-fast aux task prefers main_runtime["model"] over global _read_main_model_for_aux().
    monkeypatch.setattr(aux, "_task_prefers_fast_model", lambda task: False)
    monkeypatch.setattr(aux, "_read_main_model_for_aux", lambda: "claude-sonnet-4-5")
    resp_non_fast = aux.call_llm(
        "custom_heavy_aux",
        main_runtime={"provider": "pool-llm", "model": "gpt-6.1-sol", "session_id": "sess-heavy-1"},
        messages=[{"role": "user", "content": "heavy aux task"}],
        max_tokens=16,
    )
    assert aux.extract_content_or_reasoning(resp_non_fast) == "routed:gpt-6.1-sol"
    assert seen[-1][0] == "/v1/responses"
    assert seen[-1][3]["x-hermes-session-id"] == "sess-heavy-1"


def test_cron_session_emits_x_hermes_workload_cron(monkeypatch):
    from agent.pool_llm_route import pool_llm_attribution_headers
    from gateway.session_context import _VAR_MAP

    # Explicit env HERMES_CRON_SESSION=1 tags workload=cron
    hdrs_env = pool_llm_attribution_headers(env={"HERMES_CRON_SESSION": "1"}, session_id="local-cron-1")
    assert hdrs_env["X-Hermes-Workload"] == "cron"

    # Normal interactive session (no cron context) omits X-Hermes-Workload so hub-gateway inherits interactive
    hdrs_interactive = pool_llm_attribution_headers(env={}, session_id="sess-desktop-1")
    assert "X-Hermes-Workload" not in hdrs_interactive

    # Live ContextVar HERMES_CRON_SESSION="1" (set by _CronRunScope.enter) tags workload=cron without os.environ
    monkeypatch.delenv("HERMES_WORKLOAD", raising=False)
    monkeypatch.delenv("HERMES_CARD_ID", raising=False)
    monkeypatch.delenv("HERMES_CONTROL_PLANE_CARD_ID", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_WORKER_TASK", raising=False)
    monkeypatch.delenv("HERMES_WORKER_CARD_ROLE", raising=False)
    monkeypatch.delenv("HERMES_CRON_SESSION", raising=False)
    tok = _VAR_MAP["HERMES_CRON_SESSION"].set("1")
    try:
        hdrs_ctx = pool_llm_attribution_headers(session_id="local-cron-2")
        assert hdrs_ctx["X-Hermes-Workload"] == "cron"
    finally:
        _VAR_MAP["HERMES_CRON_SESSION"].reset(tok)
    hdrs_after = pool_llm_attribution_headers(session_id="sess-desktop-2")
    assert "X-Hermes-Workload" not in hdrs_after

    # os.environ HERMES_CRON_SESSION=1 works when ContextVar is _UNSET, and ContextVar="" masks it
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    assert pool_llm_attribution_headers(session_id="local-cron-3")["X-Hermes-Workload"] == "cron"
    mask_tok = _VAR_MAP["HERMES_CRON_SESSION"].set("")
    try:
        assert "X-Hermes-Workload" not in pool_llm_attribution_headers(session_id="sess-desktop-3")
    finally:
        _VAR_MAP["HERMES_CRON_SESSION"].reset(mask_tok)
