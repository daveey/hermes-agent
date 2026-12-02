"""``provider: pool-llm`` resolves to the pool-llm v2 router base URL and real SDK-shaped calls reach it."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent.model_routing import ModelRoutingError
from agent.secret_scope import reset_multiplex_context, reset_secret_scope, set_multiplex_context, set_secret_scope
from hermes_cli import runtime_provider
from hermes_cli.pool_llm_route import pool_llm_api_mode, pool_llm_base_url, resolve_pool_llm_runtime


@pytest.fixture
def pool_llm_v2():
    seen: list[tuple[str, str | None, dict]] = []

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
            seen.append((self.path, auth, body))
            if self.path == "/v1/messages":
                return self._send({"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
                                   "content": [{"type": "text", "text": "pong"}], "stop_reason": "end_turn",
                                   "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})
            if self.path == "/v1/chat/completions":
                return self._send({"id": "c1", "object": "chat.completion", "created": 0, "model": body["model"],
                                   "choices": [{"index": 0, "finish_reason": "stop",
                                                "message": {"role": "assistant", "content": "pong"}}]})
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    finally:
        srv.shutdown()
        srv.server_close()


def _configure(monkeypatch, base_url, model, *, provider="pool-llm", extra_cfg=None):
    cfg = {"model": {"provider": provider, "default": model},
           "pool_llm": {"base_url": base_url + "/v1", "api_key_env": "POOL_TOKEN"}}
    if extra_cfg:
        cfg.update(extra_cfg)
    monkeypatch.setattr(runtime_provider, "load_config", lambda: cfg)
    monkeypatch.setenv("POOL_TOKEN", "pool-serve-token")
    monkeypatch.delenv("HERMES_POOL_LLM_BASE_URL", raising=False)


def test_base_url_and_api_mode_rules():
    assert pool_llm_base_url({}, env={}) == "http://127.0.0.1:8765"
    assert pool_llm_base_url({"pool_llm": {"base_url": "http://h:1/v1/"}}, env={}) == "http://h:1"
    assert pool_llm_base_url({"pool_llm": {"base_url": "http://h:1"}},
                             env={"HERMES_POOL_LLM_BASE_URL": "http://env:2"}) == "http://env:2"
    assert pool_llm_api_mode("claude-sonnet-4-5") == "anthropic_messages"
    assert pool_llm_api_mode("auto") == "anthropic_messages"
    assert pool_llm_api_mode("class:fast") == "anthropic_messages"
    assert pool_llm_api_mode("auto-custom") == "chat_completions"
    assert pool_llm_api_mode("gpt-5") == "chat_completions"
    assert pool_llm_api_mode("gpt-5", "codex_responses") == "codex_responses"
    rt = resolve_pool_llm_runtime("k", "http://x:3/v1", "gpt-5", {}, {}, env={})
    assert (rt["base_url"], rt["api_key"], rt["api_mode"]) == ("http://x:3/v1", "k", "chat_completions")
    assert resolve_pool_llm_runtime(None, None, None, {}, {}, env={})["api_key"] == "no-key-required"


def test_whitespace_normalization_and_alias_and_disabled(monkeypatch):
    cfg = {"pool_llm": {"base_url": "  http://cfg:9/v1/  ", "api_key_env": "   "}}
    rt = resolve_pool_llm_runtime("   ", "   ", "  auto-custom  ", cfg, {},
                                  env={"POOL_LLM_API_KEY": "  tok  "})
    assert (rt["base_url"], rt["api_key"], rt["api_mode"]) == ("http://cfg:9/v1", "tok", "chat_completions")
    rt_explicit = resolve_pool_llm_runtime("  ek  ", "  http://exp:8/v1/  ", "claude-sonnet-4-5", cfg, {}, env={})
    assert (rt_explicit["base_url"], rt_explicit["api_key"], rt_explicit["api_mode"]) == (
        "http://exp:8", "ek", "anthropic_messages")

    _configure(monkeypatch, "http://127.0.0.1:9000", "claude-sonnet-4-5", provider="pool_llm")
    alias_rt = runtime_provider.resolve_runtime_provider()
    assert (alias_rt["provider"], alias_rt["api_mode"], alias_rt["base_url"]) == (
        "pool-llm", "anthropic_messages", "http://127.0.0.1:9000")

    _configure(monkeypatch, "http://127.0.0.1:9000", "claude-sonnet-4-5",
               extra_cfg={"providers": {"pool-llm": {"enabled": False}}})
    with pytest.raises(ValueError, match="disabled in config"):
        runtime_provider.resolve_runtime_provider()


def test_secret_scope_isolation(monkeypatch):
    monkeypatch.setenv("POOL_TOKEN", "process-env-token")
    monkeypatch.setenv("HERMES_POOL_LLM_BASE_URL", "http://process-env:1111")
    token = set_secret_scope({"POOL_TOKEN": "scoped-token", "HERMES_POOL_LLM_BASE_URL": "http://scoped:2222/v1"})
    try:
        rt = resolve_pool_llm_runtime(None, None, "claude-sonnet-4-5",
                                      {"pool_llm": {"api_key_env": "POOL_TOKEN"}}, {})
        assert (rt["base_url"], rt["api_key"]) == ("http://scoped:2222", "scoped-token")
    finally:
        reset_secret_scope(token)

    mux_token = set_multiplex_context(True)
    empty_token = set_secret_scope({})
    try:
        rt_empty = resolve_pool_llm_runtime(None, None, "claude-sonnet-4-5",
                                            {"pool_llm": {"api_key_env": "POOL_TOKEN"}}, {})
        assert (rt_empty["base_url"], rt_empty["api_key"]) == ("http://127.0.0.1:8765", "no-key-required")
    finally:
        reset_secret_scope(empty_token)
        reset_multiplex_context(mux_token)


def test_class_selector_routes_to_pool_llm_unless_managed(monkeypatch):
    _configure(monkeypatch, "http://127.0.0.1:8765", "gpt-5", provider="openai")
    rt_explicit = runtime_provider.resolve_runtime_provider(requested="pool-llm", target_model="class:fast")
    assert (rt_explicit["provider"], rt_explicit["api_mode"], rt_explicit["base_url"]) == (
        "pool-llm", "anthropic_messages", "http://127.0.0.1:8765")

    _configure(monkeypatch, "http://127.0.0.1:8765", "gpt-5", provider="pool-llm")
    rt_cfg = runtime_provider.resolve_runtime_provider(target_model="class:fast")
    assert (rt_cfg["provider"], rt_cfg["api_mode"], rt_cfg["base_url"]) == (
        "pool-llm", "anthropic_messages", "http://127.0.0.1:8765")

    managed_cfg = {"model_routing": {"enabled": True, "enforce_subscription_only": True, "routes": {}}}
    with pytest.raises(ModelRoutingError):
        runtime_provider.resolve_runtime_provider(requested="pool-llm", target_model="class:fast",
                                                  routing_config=managed_cfg)
    with pytest.raises(ModelRoutingError):
        runtime_provider.resolve_runtime_provider(target_model="class:fast", routing_config=managed_cfg)


def test_anthropic_route_reaches_pool_llm_v2_messages(pool_llm_v2, monkeypatch):
    anthropic = pytest.importorskip("anthropic")
    base, seen = pool_llm_v2
    _configure(monkeypatch, base, "claude-sonnet-4-5")
    rt = runtime_provider.resolve_runtime_provider()
    assert (rt["provider"], rt["api_mode"], rt["base_url"]) == ("pool-llm", "anthropic_messages", base)
    reply = anthropic.Anthropic(base_url=rt["base_url"], api_key=rt["api_key"]).messages.create(
        model="claude-sonnet-4-5", max_tokens=8, messages=[{"role": "user", "content": "ping"}])
    assert reply.content[0].text == "pong"
    assert seen[-1][:2] == ("/v1/messages", "pool-serve-token")


def test_openai_route_reaches_pool_llm_v2_chat(pool_llm_v2, monkeypatch):
    openai = pytest.importorskip("openai")
    base, seen = pool_llm_v2
    _configure(monkeypatch, base, "claude-sonnet-4-5")
    rt = runtime_provider.resolve_runtime_provider(target_model="gpt-5")
    assert (rt["api_mode"], rt["base_url"]) == ("chat_completions", base + "/v1")
    reply = openai.OpenAI(base_url=rt["base_url"], api_key=rt["api_key"]).chat.completions.create(
        model="gpt-5", messages=[{"role": "user", "content": "ping"}])
    assert reply.choices[0].message.content == "pong"
    assert seen[-1][:2] == ("/v1/chat/completions", "Bearer pool-serve-token")
