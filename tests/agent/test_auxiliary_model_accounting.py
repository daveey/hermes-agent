"""Model-less compatible responses retain their successful wire model in usage."""
from contextlib import ExitStack
from functools import partial
import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
from openai import AsyncOpenAI, OpenAI
import pytest

from agent import auxiliary_client as ac
from agent.class_routing import auxiliary as class_aux
from agent.aux_accounting import reset_accounting_context, set_accounting_context
from tests._fixtures.persistence_sqlite._holder import StoreHolder
from tests._fixtures.persistence_sqlite.conversation._store.sessions import create_session
from tests._fixtures.persistence_sqlite.conversation._store.usage import record_auxiliary_usage


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("reported_model", [None, "", "  ", "served-model"])
@pytest.mark.parametrize("route", ["legacy", "class", "class_recovery"])
def test_public_aux_call_records_successful_request_model(tmp_path, monkeypatch, async_mode, reported_model, route):
    """Real public call, SDK parsing and ledger; recovery changes the successful wire model."""
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        if route == "class_recovery" and len(requests) == 1:
            return httpx.Response(500, json={"error": {"message": "temporary", "type": "server_error"}})
        body = {
            "id": "test-completion", "object": "chat.completion", "created": 0,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 17, "completion_tokens": 3, "total_tokens": 20},
        }
        if reported_model is not None:
            body["model"] = reported_model
        return httpx.Response(200, json=body)

    with ExitStack() as cleanup:
        transport = httpx.MockTransport(respond)
        http_client: Any = httpx.AsyncClient(transport=transport) if async_mode else httpx.Client(transport=transport)
        client_cls = AsyncOpenAI if async_mode else OpenAI
        client: Any = client_cls(api_key="test-only", base_url="https://compatible.invalid/v1",
                            http_client=http_client, max_retries=0)
        cleanup.callback(lambda: asyncio.run(client.close()) if async_mode else client.close())
        monkeypatch.setattr(ac, "resolve_provider_client", lambda *a, **kw: (client, "requested-model"))
        monkeypatch.setattr("agent.usage_pricing.estimate_usage_cost", lambda *a, **kw: SimpleNamespace(amount_usd=None))
        if route != "legacy":
            monkeypatch.setattr(class_aux, "_class_request", lambda *a: ("standard", {}))
            def prepare(task, options, request, failed):
                model = "failed-primary" if route == "class_recovery" and not requests else "requested-model"
                runtime = {"provider": "custom", "api_mode": "chat_completions", "base_url": "https://compatible.invalid/v1", "model": model}
                return runtime, client, {"model": model, "messages": options["messages"]}
            monkeypatch.setattr(class_aux, "_prepare", prepare)
            monkeypatch.setattr(class_aux, "_recover", lambda *a: None)
            monkeypatch.setattr(ac, "_to_async_client", lambda c, model: (c, model))
            monkeypatch.setattr(ac, "_close_cached_client", lambda *a, **kw: None)
        db = StoreHolder(tmp_path / "state.db")
        cleanup.callback(db.close)
        create_session(db, "model-label", source="cli")
        store = SimpleNamespace(record_auxiliary_usage=partial(record_auxiliary_usage, db))
        token = set_accounting_context(store, "model-label")
        cleanup.callback(reset_accounting_context, token)
        kwargs: dict[str, Any] = dict(task="title_generation", provider="custom", model="requested-model",
                      base_url="https://compatible.invalid/v1", api_key="test-only",
                      messages=[{"role": "user", "content": "title"}])
        response = asyncio.run(ac.async_call_llm(**kwargs)) if async_mode else ac.call_llm(**kwargs)
        rows = db._conn.execute("SELECT model, input_tokens, output_tokens, api_call_count FROM session_model_usage").fetchall()
        assert [tuple(row) for row in rows] == [("served-model" if reported_model == "served-model" else "requested-model", 17, 3, 1)]
        assert requests[-1]["model"] == "requested-model"
        if route == "class_recovery":
            assert [request["model"] for request in requests] == ["failed-primary", "requested-model"]
        assert response.choices[0].message.content == "ok"
