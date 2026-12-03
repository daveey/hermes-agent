"""``provider: pool-llm`` resolves to the pool-llm v2 router base URL and real SDK-shaped calls reach it."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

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


def _configure(monkeypatch, base_url, model):
    cfg = {"model": {"provider": "pool-llm", "default": model},
           "pool_llm": {"base_url": base_url + "/v1", "api_key_env": "POOL_TOKEN"}}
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
    assert pool_llm_api_mode("gpt-5") == "chat_completions"
    assert pool_llm_api_mode("gpt-5", "codex_responses") == "codex_responses"
    rt = resolve_pool_llm_runtime("k", "http://x:3/v1", "gpt-5", {}, {}, env={})
    assert (rt["base_url"], rt["api_key"], rt["api_mode"]) == ("http://x:3/v1", "k", "chat_completions")
    assert resolve_pool_llm_runtime(None, None, None, {}, {}, env={})["api_key"] == "no-key-required"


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

