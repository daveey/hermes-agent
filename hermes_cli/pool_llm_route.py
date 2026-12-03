"""Inference routing through a ``pool-llm`` v2 router (``provider: pool-llm``).

The pool-llm v2 router (``hermes-pool-llm serve``) exposes Anthropic ``/v1/messages`` at its
root and OpenAI ``/v1/chat/completions`` + ``/v1/responses`` under ``/v1``, and fails over across
subscription pools itself. Hermes only needs its base URL and the serve token:

    model:
      provider: pool-llm
      default: claude-sonnet-4-5        # or "auto" / "class:<tier>" for router-side model choice
    pool_llm:
      base_url: http://127.0.0.1:8765   # or HERMES_POOL_LLM_BASE_URL
      api_key_env: POOL_LLM_API_KEY     # env var holding the serve token (optional)
      api_mode: auto                    # auto | anthropic_messages | chat_completions | codex_responses
"""

from __future__ import annotations

import os
from typing import Any, Mapping, Optional

POOL_LLM_PROVIDERS = frozenset({"pool-llm", "pool_llm", "poolllm"})
DEFAULT_BASE_URL = "http://127.0.0.1:8765"
BASE_URL_ENV = "HERMES_POOL_LLM_BASE_URL"
_API_MODES = frozenset({"anthropic_messages", "chat_completions", "codex_responses"})
_ANTHROPIC_HINTS = ("claude", "anthropic/", "auto", "class:")


def pool_llm_base_url(config: Optional[Mapping[str, Any]] = None,
                      env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    section = (config or {}).get("pool_llm")
    section = section if isinstance(section, Mapping) else {}
    url = (env.get(BASE_URL_ENV) or "").strip() or str(section.get("base_url") or "").strip()
    url = (url or DEFAULT_BASE_URL).rstrip("/")
    return url.removesuffix("/v1")  # stored as the router root


def pool_llm_api_mode(model: str, configured: str = "") -> str:
    """Anthropic-family (and router-chosen ``auto``/``class:``) models use /v1/messages; the rest chat."""
    if configured in _API_MODES:
        return configured
    lowered = (model or "").strip().lower()
    return "anthropic_messages" if any(lowered.startswith(h) for h in _ANTHROPIC_HINTS) else "chat_completions"


def resolve_pool_llm_runtime(explicit_api_key: Optional[str], explicit_base_url: Optional[str],
                             target_model: Optional[str], config: Mapping[str, Any],
                             model_cfg: Mapping[str, Any], env: Optional[Mapping[str, str]] = None
                             ) -> dict[str, Any]:
    env = os.environ if env is None else env
    raw_section = config.get("pool_llm")
    section: Mapping[str, Any] = raw_section if isinstance(raw_section, Mapping) else {}
    root = (explicit_base_url or "").rstrip("/") or pool_llm_base_url(config, env)
    root = root.removesuffix("/v1")
    model = str(target_model or model_cfg.get("default") or "auto")
    api_mode = pool_llm_api_mode(model, str(section.get("api_mode") or "").strip())
    key_env = str(section.get("api_key_env") or "POOL_LLM_API_KEY")
    api_key = explicit_api_key or (env.get(key_env) or "").strip() or "no-key-required"
    # The Anthropic SDK appends /v1/messages itself; OpenAI-style clients expect the /v1 root.
    base_url = root if api_mode == "anthropic_messages" else root + "/v1"
    return {"provider": "pool-llm", "api_mode": api_mode, "base_url": base_url, "api_key": api_key,
            "source": "pool-llm", "requested_provider": "pool-llm"}
