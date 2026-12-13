"""Resolve a pool reply's billing identity without changing the requested route.

A model name alone does not establish API billing: subscription and API backends
can serve the same model. Absent an explicit provider, keep cost unknown.
"""
from __future__ import annotations


def response_billing_route(agent, response):
    model, provider, base_url = agent.model, agent.provider, agent.base_url
    if provider != "pool-llm":
        return model, provider, base_url
    headers = getattr(response, "_hermes_billing_headers", {})
    served_model = headers.get("x-hermes-llm-model") or getattr(response, "model", None)
    served_provider = headers.get("x-hermes-llm-provider") or getattr(response, "provider", None)
    if isinstance(served_model, str) and served_model and not served_model.startswith("class:"):
        model = served_model
    if isinstance(served_provider, str) and served_provider:
        provider = served_provider
        # A pool URL is not the actual provider's billing endpoint.
        base_url = None
    return model, provider, base_url


def attach_billing_headers(response, raw):
    headers = getattr(raw, "headers", {})
    response._hermes_billing_headers = {
        key: headers.get(key) for key in ("x-hermes-llm-model", "x-hermes-llm-provider")
        if headers.get(key)
    }
    return response
