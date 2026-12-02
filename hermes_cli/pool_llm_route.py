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

from typing import Any, Mapping, Optional

from agent.secret_scope import get_secret_str

POOL_LLM_PROVIDERS = frozenset({"pool-llm", "pool_llm", "poolllm"})
DEFAULT_BASE_URL = "http://127.0.0.1:8765"
BASE_URL_ENV = "HERMES_POOL_LLM_BASE_URL"
_API_MODES = frozenset({"anthropic_messages", "chat_completions", "codex_responses"})
_ANTHROPIC_PREFIXES = ("claude", "anthropic/", "class:")


def _env_value(name: str, env: Optional[Mapping[str, str]]) -> str:
    if env is not None:
        return str(env.get(name) or "").strip()
    return get_secret_str(name, "").strip()


def pool_llm_base_url(config: Optional[Mapping[str, Any]] = None,
                      env: Optional[Mapping[str, str]] = None) -> str:
    section = (config or {}).get("pool_llm")
    section = section if isinstance(section, Mapping) else {}
    url = _env_value(BASE_URL_ENV, env) or str(section.get("base_url") or "").strip()
    url = (url or DEFAULT_BASE_URL).rstrip("/")
    return url.removesuffix("/v1")  # stored as the router root


def pool_llm_api_mode(model: str, configured: str = "") -> str:
    """Anthropic-family (and router-chosen ``auto``/``class:``) models use /v1/messages; the rest chat."""
    configured_mode = str(configured or "").strip()
    if configured_mode in _API_MODES:
        return configured_mode
    lowered = str(model or "").strip().lower()
    if lowered == "auto" or lowered.startswith(_ANTHROPIC_PREFIXES):
        return "anthropic_messages"
    return "chat_completions"


def resolve_pool_llm_runtime(explicit_api_key: Optional[str], explicit_base_url: Optional[str],
                             target_model: Optional[str], config: Mapping[str, Any],
                             model_cfg: Mapping[str, Any], env: Optional[Mapping[str, str]] = None
                             ) -> dict[str, Any]:
    raw_section = config.get("pool_llm")
    section: Mapping[str, Any] = raw_section if isinstance(raw_section, Mapping) else {}
    explicit_root = str(explicit_base_url or "").strip().rstrip("/")
    root = (explicit_root or pool_llm_base_url(config, env)).removesuffix("/v1")
    model = str(target_model or "").strip() or str(model_cfg.get("default") or "").strip() or "auto"
    api_mode = pool_llm_api_mode(model, str(section.get("api_mode") or "").strip())
    key_env = str(section.get("api_key_env") or "").strip() or "POOL_LLM_API_KEY"
    api_key = str(explicit_api_key or "").strip() or _env_value(key_env, env) or "no-key-required"
    # The Anthropic SDK appends /v1/messages itself; OpenAI-style clients expect the /v1 root.
    base_url = root if api_mode == "anthropic_messages" else root + "/v1"
    return {"provider": "pool-llm", "api_mode": api_mode, "base_url": base_url, "api_key": api_key,
            "source": "pool-llm", "requested_provider": "pool-llm"}
