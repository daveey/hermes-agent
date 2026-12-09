"""Model-less compatible responses must retain their successful wire model in usage."""
from functools import partial
import asyncio
import json
from types import SimpleNamespace

import httpx
from openai import AsyncOpenAI, OpenAI
import pytest

from agent import auxiliary_client as ac
from agent.aux_accounting import reset_accounting_context, set_accounting_context
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.usage import record_auxiliary_usage


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("reported_model", [None, "", "  ", "served-model"])
def test_public_aux_call_records_successful_request_model(tmp_path, monkeypatch, async_mode, reported_model):
    """Exercise the SDK's permissive model parsing and real public-call accounting, not the recorder alone."""
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        body = {
            "id": "test-completion", "object": "chat.completion", "created": 0,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 17, "completion_tokens": 3, "total_tokens": 20},
        }
        if reported_model is not None:
            body["model"] = reported_model
        return httpx.Response(200, json=body)

    transport = httpx.MockTransport(respond)
    http_client = httpx.AsyncClient(transport=transport) if async_mode else httpx.Client(transport=transport)
    client_cls = AsyncOpenAI if async_mode else OpenAI
    client = client_cls(api_key="test-only", base_url="https://compatible.invalid/v1", http_client=http_client)
    monkeypatch.setattr(ac, "resolve_provider_client", lambda *a, **kw: (client, "requested-model"))
    monkeypatch.setattr("agent.usage_pricing.estimate_usage_cost", lambda *a, **kw: SimpleNamespace(amount_usd=None))
    db = StoreHolder(tmp_path / "state.db")
    create_session(db, "model-label", source="cli")
    store = SimpleNamespace(record_auxiliary_usage=partial(record_auxiliary_usage, db))
    token = set_accounting_context(store, "model-label")
    try:
        kwargs = dict(task="title_generation", provider="custom", model="requested-model",
                      base_url="https://compatible.invalid/v1", api_key="test-only",
                      messages=[{"role": "user", "content": "title"}])
        if async_mode:
            async def run():
                try:
                    return await ac.async_call_llm(**kwargs)
                finally:
                    await client.close()
            response = asyncio.run(run())
        else:
            try:
                response = ac.call_llm(**kwargs)
            finally:
                client.close()
    finally:
        reset_accounting_context(token)
    try:
        rows = db._conn.execute("SELECT model, input_tokens, output_tokens, api_call_count FROM session_model_usage").fetchall()
        assert [tuple(row) for row in rows] == [("served-model" if reported_model == "served-model" else "requested-model", 17, 3, 1)]
        assert requests[0]["model"] == "requested-model"
        assert response.choices[0].message.content == "ok"
    finally:
        db.close()
