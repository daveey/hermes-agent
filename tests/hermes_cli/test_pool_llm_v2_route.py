"""``provider: pool-llm`` / ``hermes-llm`` routing, wire selection, and ``X-Hermes-*`` attribution headers."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from hermes_cli import runtime_provider
from hermes_cli.pool_llm_route import (
    POOL_LLM_PROVIDERS,
    normalize_pool_llm_base_url,
    pool_llm_api_mode,
    pool_llm_attribution_headers,
    pool_llm_base_url,
    resolve_pool_llm_runtime,
)


@pytest.fixture
def pool_llm_v2():
    seen: list[tuple[str, str | None, dict, dict[str, str]]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, body):
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
            auth = self.headers.get("x-api-key") or self.headers.get("Authorization")
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            seen.append((self.path, auth, body, hdrs))
            if self.path == "/v1/messages":
                return self._send({
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": body["model"],
                    "content": [{"type": "text", "text": "pong"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                })
            if self.path == "/v1/responses":
                return self._send({
                    "id": "resp_1",
                    "object": "response",
                    "created_at": 0,
                    "status": "completed",
                    "model": body["model"],
                    "output": [
                        {
                            "id": "msg_out_1",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "pong", "annotations": []}],
                        }
                    ],
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                })
            if self.path == "/v1/chat/completions":
                return self._send({
                    "id": "c1",
                    "object": "chat.completion",
                    "created": 0,
                    "model": body["model"],
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "pong"}}],
                })
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    finally:
        srv.shutdown()
        srv.server_close()


def _configure(monkeypatch, base_url, model, *, provider="pool-llm"):
    cfg = {
        "model": {"provider": provider, "default": model},
        "pool_llm": {"base_url": base_url + "/v1", "api_key_env": "POOL_TOKEN"},
    }
    monkeypatch.setattr(runtime_provider, "load_config", lambda: cfg)
    monkeypatch.setenv("POOL_TOKEN", "pool-serve-token")
    for var in ("HERMES_LLM_URL", "HERMES_LLM_BASE_URL", "HERMES_POOL_LLM_BASE_URL", "HERMES_POOL_LLM_URL"):
        monkeypatch.delenv(var, raising=False)


def test_provider_aliases():
    assert POOL_LLM_PROVIDERS == frozenset({"pool-llm", "pool_llm", "poolllm", "hermes-llm", "hermes_llm"})


def test_base_url_and_api_mode_rules():
    assert pool_llm_base_url({}, env={}) == "http://127.0.0.1:8765"
    assert pool_llm_base_url({"pool_llm": {"base_url": "http://h:1/v1/"}}, env={}) == "http://h:1"
    assert pool_llm_base_url(
        {"hermes_llm": {"base_url": "http://hermes:9/v1/"}, "pool_llm": {"base_url": "http://pool:1"}},
        env={},
    ) == "http://hermes:9"
    assert pool_llm_base_url(
        {"hermes_llm": {"base_url": "http://hermes:9"}},
        env={
            "HERMES_LLM_URL": "http://llm-url:10/v1/",
            "HERMES_LLM_BASE_URL": "http://llm-base:11",
            "HERMES_POOL_LLM_BASE_URL": "http://pool-base:12",
            "HERMES_POOL_LLM_URL": "http://pool-url:13",
        },
    ) == "http://llm-url:10"
    assert pool_llm_base_url({}, env={"HERMES_LLM_BASE_URL": "http://llm-base:11/v1"}) == "http://llm-base:11"
    assert pool_llm_base_url({}, env={"HERMES_POOL_LLM_BASE_URL": "http://env:2"}) == "http://env:2"
    assert pool_llm_base_url({}, env={"HERMES_POOL_LLM_URL": "http://pool-url:13/"}) == "http://pool-url:13"

    # Anthropic wire: claude*, anthropic/*, auto, class:*, empty
    for model in ("claude-sonnet-4-5", "claude-opus-4-7", "anthropic/claude-sonnet-4-6", "class:deep", "auto", ""):
        assert pool_llm_api_mode(model) == "anthropic_messages", model

    # Codex Responses wire: gpt-*, o1*, o3*, o4*, codex*, openai/*, grok*, xai/*, x-ai/*
    for model in (
        "gpt-6.1-sol",
        "gpt-5",
        "o1-pro",
        "o3-mini",
        "o4-mini",
        "codex-mini",
        "openai/gpt-6.1-sol",
        "grok-4.7",
        "xai/grok-4.7",
        "x-ai/grok-4.7",
    ):
        assert pool_llm_api_mode(model) == "codex_responses", model

    # Chat Completions wire: gemini*, google/*, openrouter/*, etc.
    for model in ("gemini-3.8-flash", "google/gemini-3.8-pro", "openrouter/deepseek/deepseek-r1"):
        assert pool_llm_api_mode(model) == "chat_completions", model

    # Explicit configured mode wins
    assert pool_llm_api_mode("gpt-6.1-sol", "chat_completions") == "chat_completions"
    assert pool_llm_api_mode("gemini-3.8-flash", "codex_responses") == "codex_responses"

    rt = resolve_pool_llm_runtime("k", "http://x:3/v1", "gpt-6.1-sol", {}, {}, env={})
    assert (rt["base_url"], rt["api_key"], rt["api_mode"]) == ("http://x:3/v1", "k", "codex_responses")
    assert resolve_pool_llm_runtime(None, None, None, {}, {}, env={})["api_key"] == "no-key-required"


def test_hermes_llm_url_and_token_resolution(tmp_path, monkeypatch):
    token_file = tmp_path / "hermes-llm-token"
    token_file.write_text("file-secret-token\n", encoding="utf-8")

    # Priority: explicit_api_key > configured api_key_env > HERMES_LLM_TOKEN > POOL_LLM_API_KEY > HERMES_POOL_LLM_TOKEN > token file > fallback
    env_all = {
        "HERMES_LLM_URL": "http://127.0.0.1:9988/v1/",
        "CUSTOM_KEY": "custom-env-token",
        "HERMES_LLM_TOKEN": "hermes-llm-token",
        "POOL_LLM_API_KEY": "pool-api-key",
        "HERMES_POOL_LLM_TOKEN": "pool-token",
        "HERMES_LLM_TOKEN_FILE": str(token_file),
    }
    rt = resolve_pool_llm_runtime("explicit-tok", None, "claude-opus-4-7", {"hermes_llm": {"api_key_env": "CUSTOM_KEY"}}, {}, env=env_all)
    assert (rt["base_url"], rt["api_key"], rt["api_mode"]) == ("http://127.0.0.1:9988", "explicit-tok", "anthropic_messages")

    rt = resolve_pool_llm_runtime(None, None, "gpt-6.1-sol", {"hermes_llm": {"api_key_env": "CUSTOM_KEY"}}, {}, env=env_all)
    assert (rt["base_url"], rt["api_key"], rt["api_mode"]) == ("http://127.0.0.1:9988/v1", "custom-env-token", "codex_responses")

    rt = resolve_pool_llm_runtime(None, None, "gpt-6.1-sol", {}, {}, env=env_all)
    assert rt["api_key"] == "hermes-llm-token"

    env_no_llm = {k: v for k, v in env_all.items() if k != "HERMES_LLM_TOKEN"}
    assert resolve_pool_llm_runtime(None, None, "gpt-6.1-sol", {}, {}, env=env_no_llm)["api_key"] == "pool-api-key"

    env_pool_tok = {k: v for k, v in env_no_llm.items() if k != "POOL_LLM_API_KEY"}
    assert resolve_pool_llm_runtime(None, None, "gpt-6.1-sol", {}, {}, env=env_pool_tok)["api_key"] == "pool-token"

    env_file_only = {"HERMES_LLM_TOKEN_FILE": str(token_file)}
    assert resolve_pool_llm_runtime(None, None, "gpt-6.1-sol", {}, {}, env=env_file_only)["api_key"] == "file-secret-token"

    # Hermetic custom env={} must NOT read ~/.config/hermes-llm/token from developer's disk.
    fake_home = tmp_path / "home"
    default_tok = fake_home / ".config" / "hermes-llm" / "token"
    default_tok.parent.mkdir(parents=True)
    default_tok.write_text("leaked-host-token\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    assert resolve_pool_llm_runtime(None, None, "auto", {}, {}, env={})["api_key"] == "no-key-required"


def test_pool_llm_attribution_headers():
    headers = pool_llm_attribution_headers(
        env={
            "HERMES_LANE": "hermes\r\n",
            "HERMES_CONTROL_PLANE_CARD_ID": "t_card_123",
            "HERMES_CONTROL_PLANE_RUN_ID": "run_456",
            "HERMES_WORKER_CARD_ROLE": "vetter",
            "HERMES_SESSION_ID": "env-sess",
            "HERMES_HOST": "worker-a1\n",
        },
    )
    assert headers == {
        "X-Hermes-Workload": "vetter",
        "X-Hermes-Lane": "hermes",
        "X-Hermes-Session-Id": "env-sess",
        "X-Hermes-Card-Id": "t_card_123",
        "X-Hermes-Run-Id": "run_456",
        "X-Hermes-Host": "worker-a1",
    }

    # Worker fallback when card_id or kanban task is present without vetter role
    worker_headers = pool_llm_attribution_headers(
        env={"HERMES_CONTROL_PLANE_CARD_ID": "t_abc", "HERMES_HOST": "h1"},
        session_id="explicit-sess",
    )
    assert worker_headers["X-Hermes-Workload"] == "worker"
    assert worker_headers["X-Hermes-Session-Id"] == "explicit-sess"
    assert worker_headers["X-Hermes-Card-Id"] == "t_abc"
    assert "X-Hermes-Lane" not in worker_headers
    assert "X-Hermes-Run-Id" not in worker_headers

    # Explicit workload overrides env role
    override_headers = pool_llm_attribution_headers(
        env={"HERMES_WORKER_CARD_ROLE": "vetter", "HERMES_WORKLOAD": "env-wl"},
        workload="cli",
    )
    assert override_headers["X-Hermes-Workload"] == "cli"
    assert override_headers["X-Hermes-Host"]

    # Non-ASCII punctuation (e.g. U+2019 in macOS hostnames) + CR/LF stripped so httpx ASCII encoding never raises
    mac_headers = pool_llm_attribution_headers(
        env={"HERMES_HOST": "David\u2019s-MacBook.local\r\n", "HERMES_LANE": "core"},
        session_id="sess-mac",
    )
    assert mac_headers["X-Hermes-Host"] == "Davids-MacBook.local"
    assert all(0x20 <= ord(ch) < 0x7F for ch in mac_headers["X-Hermes-Host"])


def test_anthropic_route_reaches_pool_llm_v2_messages(pool_llm_v2, monkeypatch):
    anthropic = pytest.importorskip("anthropic")
    base, seen = pool_llm_v2
    _configure(monkeypatch, base, "claude-sonnet-4-5", provider="hermes-llm")
    rt = runtime_provider.resolve_runtime_provider(requested="hermes-llm")
    assert (rt["provider"], rt["api_mode"], rt["base_url"]) == ("pool-llm", "anthropic_messages", base)
    reply = anthropic.Anthropic(base_url=rt["base_url"], api_key=rt["api_key"]).messages.create(
        model="claude-sonnet-4-5", max_tokens=8, messages=[{"role": "user", "content": "ping"}]
    )
    assert reply.content[0].text == "pong"
    assert seen[-1][:2] == ("/v1/messages", "pool-serve-token")


def test_codex_responses_and_chat_routes_reach_pool_llm_v2(pool_llm_v2, monkeypatch):
    openai = pytest.importorskip("openai")
    base, seen = pool_llm_v2
    _configure(monkeypatch, base, "claude-sonnet-4-5")

    rt_resp = runtime_provider.resolve_runtime_provider(target_model="gpt-6.1-sol")
    assert (rt_resp["api_mode"], rt_resp["base_url"]) == ("codex_responses", base + "/v1")
    resp = openai.OpenAI(base_url=rt_resp["base_url"], api_key=rt_resp["api_key"]).responses.create(
        model="gpt-6.1-sol", input="ping"
    )
    assert resp.output_text == "pong"
    assert seen[-1][:2] == ("/v1/responses", "Bearer pool-serve-token")

    rt_chat = runtime_provider.resolve_runtime_provider(target_model="gemini-3.8-flash")
    assert (rt_chat["api_mode"], rt_chat["base_url"]) == ("chat_completions", base + "/v1")
    reply = openai.OpenAI(base_url=rt_chat["base_url"], api_key=rt_chat["api_key"]).chat.completions.create(
        model="gemini-3.8-flash", messages=[{"role": "user", "content": "ping"}]
    )
    assert reply.choices[0].message.content == "pong"
    assert seen[-1][:2] == ("/v1/chat/completions", "Bearer pool-serve-token")


def test_agent_init_api_mode_and_sdk_attribution_headers(pool_llm_v2, monkeypatch):
    pytest.importorskip("anthropic")
    pytest.importorskip("openai")
    from run_agent import AIAgent

    base, seen = pool_llm_v2
    monkeypatch.setenv("HERMES_LANE", "aurora-core")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_slice_a1")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", "run_slice_a1")
    monkeypatch.setenv("HERMES_HOST", "worker-test-1")
    monkeypatch.delenv("HERMES_WORKLOAD", raising=False)
    monkeypatch.delenv("HERMES_WORKER_CARD_ROLE", raising=False)

    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
    ):
        # 1. Anthropic wire via hermes-llm (api_mode inferred from model when omitted)
        claude_agent = AIAgent(
            provider="hermes-llm",
            model="claude-sonnet-4-5",
            api_key="pool-serve-token",
            base_url=base,
            session_id="sess-claude-1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        assert claude_agent.api_mode == "anthropic_messages"
        claude_agent._anthropic_client.messages.create(
            model="claude-sonnet-4-5",
            max_tokens=8,
            messages=[{"role": "user", "content": "ping"}],
        )
        path, auth, _, hdrs = seen[-1]
        assert (path, auth) == ("/v1/messages", "pool-serve-token")
        assert hdrs["x-hermes-workload"] == "worker"
        assert hdrs["x-hermes-lane"] == "aurora-core"
        assert hdrs["x-hermes-session-id"] == "sess-claude-1"
        assert hdrs["x-hermes-card-id"] == "t_slice_a1"
        assert hdrs["x-hermes-run-id"] == "run_slice_a1"
        assert hdrs["x-hermes-host"] == "worker-test-1"

        # 2. Codex Responses wire via pool-llm (gpt-6.1-sol & grok-4.7 infer codex_responses)
        codex_agent = AIAgent(
            provider="pool-llm",
            model="gpt-6.1-sol",
            api_key="pool-serve-token",
            base_url=base + "/v1",
            session_id="sess-codex-1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        assert codex_agent.api_mode == "codex_responses"
        req_client = codex_agent._create_request_openai_client(reason="test_codex")
        try:
            req_client.responses.create(model="gpt-6.1-sol", input="ping")
        finally:
            codex_agent._close_request_openai_client(req_client, reason="test_codex_done")
        path, auth, _, hdrs = seen[-1]
        assert (path, auth) == ("/v1/responses", "Bearer pool-serve-token")
        assert hdrs["x-hermes-workload"] == "worker"
        assert hdrs["x-hermes-lane"] == "aurora-core"
        assert hdrs["x-hermes-session-id"] == "sess-codex-1"
        assert hdrs["x-hermes-card-id"] == "t_slice_a1"
        assert hdrs["x-hermes-run-id"] == "run_slice_a1"
        assert hdrs["x-hermes-host"] == "worker-test-1"

        grok_agent = AIAgent(
            provider="hermes_llm",
            model="grok-4.7",
            api_key="pool-serve-token",
            base_url=base + "/v1",
            session_id="sess-grok-1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        assert grok_agent.api_mode == "codex_responses"

        gemini_agent = AIAgent(
            provider="pool_llm",
            model="gemini-3.8-flash",
            api_key="pool-serve-token",
            base_url=base + "/v1",
            session_id="sess-gemini-1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        assert gemini_agent.api_mode == "chat_completions"

    # 3. Explicit caller headers are preserved (never overwritten) on both Anthropic and OpenAI builders
    from agent.agent_runtime_helpers import _ensure_route_client_headers
    from agent.anthropic_adapter import build_anthropic_client

    oai_kwargs = {
        "api_key": "pool-serve-token",
        "base_url": base + "/v1",
        "default_headers": {"X-Hermes-Workload": "explicit-caller"},
    }
    _ensure_route_client_headers(oai_kwargs, "pool-llm", session_id="sess-explicit")
    assert oai_kwargs["default_headers"]["X-Hermes-Workload"] == "explicit-caller"
    assert oai_kwargs["default_headers"]["X-Hermes-Session-Id"] == "sess-explicit"

    anth_client = build_anthropic_client(
        "pool-serve-token",
        base,
        provider="hermes-llm",
        session_id="sess-anth-explicit",
        default_headers={"X-Hermes-Workload": "explicit-anth-caller"},
    )
    anth_client.messages.create(
        model="claude-sonnet-4-5",
        max_tokens=8,
        messages=[{"role": "user", "content": "ping"}],
    )
    _, _, _, hdrs = seen[-1]
    assert hdrs["x-hermes-workload"] == "explicit-anth-caller"
    assert hdrs["x-hermes-session-id"] == "sess-anth-explicit"


def test_normalize_pool_llm_base_url_init_and_switch_model(pool_llm_v2, monkeypatch):
    pytest.importorskip("anthropic")
    pytest.importorskip("openai")
    from run_agent import AIAgent

    base, seen = pool_llm_v2
    assert normalize_pool_llm_base_url("", "codex_responses") == ""
    assert normalize_pool_llm_base_url("http://127.0.0.1:8765/", "codex_responses") == "http://127.0.0.1:8765/v1"
    assert normalize_pool_llm_base_url("http://127.0.0.1:8765/v1/", "codex_responses") == "http://127.0.0.1:8765/v1"
    assert normalize_pool_llm_base_url("http://127.0.0.1:8765/v1/", "anthropic_messages") == "http://127.0.0.1:8765"

    # Also verify non-ASCII HERMES_HOST works end-to-end through real httpx SDK header encoding
    monkeypatch.setenv("HERMES_HOST", "David\u2019s-MacBook.local\r\n")

    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
    ):
        # (a) Direct AIAgent init on codex_responses WITHOUT /v1 normalizes base_url to <root>/v1,
        # and then switching to claude-sonnet-4-5 strips /v1 and NEVER falls back to api.anthropic.com.
        direct_codex = AIAgent(
            provider="pool-llm",
            model="gpt-6.1-sol",
            api_key="hllm_secret_token",
            base_url=base,  # root URL without /v1
            session_id="sess-switch-1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        assert direct_codex.api_mode == "codex_responses"
        assert direct_codex.base_url == base + "/v1"
        req_oai = direct_codex._create_request_openai_client(reason="test_direct_norm")
        try:
            req_oai.responses.create(model="gpt-6.1-sol", input="ping")
        finally:
            direct_codex._close_request_openai_client(req_oai, reason="test_direct_norm_done")
        assert seen[-1][:2] == ("/v1/responses", "Bearer hllm_secret_token")
        assert seen[-1][3]["x-hermes-host"] == "Davids-MacBook.local"

        # Switch gpt-6.1-sol -> claude-sonnet-4-5 without passing base_url
        direct_codex.switch_model("claude-sonnet-4-5", "pool-llm")
        assert direct_codex.api_mode == "anthropic_messages"
        assert direct_codex.base_url == base
        assert direct_codex._anthropic_base_url == base
        assert "anthropic.com" not in str(direct_codex._anthropic_client.base_url)
        direct_codex._anthropic_client.messages.create(
            model="claude-sonnet-4-5",
            max_tokens=8,
            messages=[{"role": "user", "content": "ping"}],
        )
        assert seen[-1][:2] == ("/v1/messages", "hllm_secret_token")
        assert seen[-1][3]["x-hermes-host"] == "Davids-MacBook.local"

        # (b) Round-trip claude-sonnet-4-5 -> gpt-6.1-sol -> claude-sonnet-4-5 starting from Anthropic wire
        roundtrip = AIAgent(
            provider="pool-llm",
            model="claude-sonnet-4-5",
            api_key="hllm_roundtrip_token",
            base_url=base + "/v1",  # even if /v1 passed at init, normalizes to root for Anthropic
            session_id="sess-roundtrip",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        assert roundtrip.api_mode == "anthropic_messages"
        assert roundtrip.base_url == base
        assert roundtrip._anthropic_base_url == base

        roundtrip.switch_model("gpt-6.1-sol", "pool-llm")
        assert roundtrip.api_mode == "codex_responses"
        assert roundtrip.base_url == base + "/v1"
        req_rt = roundtrip._create_request_openai_client(reason="test_roundtrip_codex")
        try:
            req_rt.responses.create(model="gpt-6.1-sol", input="ping")
        finally:
            roundtrip._close_request_openai_client(req_rt, reason="test_roundtrip_codex_done")
        assert seen[-1][:2] == ("/v1/responses", "Bearer hllm_roundtrip_token")

        roundtrip.switch_model("claude-sonnet-4-5", "pool-llm")
        assert roundtrip.api_mode == "anthropic_messages"
        assert roundtrip.base_url == base
        assert roundtrip._anthropic_base_url == base
        assert "anthropic.com" not in str(roundtrip._anthropic_client.base_url)
        roundtrip._anthropic_client.messages.create(
            model="claude-sonnet-4-5",
            max_tokens=8,
            messages=[{"role": "user", "content": "ping"}],
        )
        assert seen[-1][:2] == ("/v1/messages", "hllm_roundtrip_token")
