"""Inference routing through a ``pool-llm`` / ``hermes-llm`` router (``provider: pool-llm``).

The router (``hermes-pool-llm serve`` / ``hermes-llm``) exposes Anthropic ``/v1/messages`` at its
root and OpenAI ``/v1/chat/completions`` + ``/v1/responses`` under ``/v1``, and fails over across
subscription pools itself. Hermes only needs its base URL and the serve token:

    model:
      provider: pool-llm                # or hermes-llm
      default: claude-sonnet-4-5        # or "auto" / "class:<tier>" for router-side model choice
    hermes_llm:                         # or pool_llm:
      base_url: http://127.0.0.1:8765   # or HERMES_LLM_URL / HERMES_POOL_LLM_BASE_URL
      api_key_env: HERMES_LLM_TOKEN     # env var holding the serve token (optional)
      api_mode: auto                    # auto | anthropic_messages | chat_completions | codex_responses
"""

from __future__ import annotations

import os
from pathlib import Path
import socket
from typing import Any, Mapping, Optional

POOL_LLM_PROVIDERS = frozenset({"pool-llm", "pool_llm", "poolllm", "hermes-llm", "hermes_llm"})
DEFAULT_BASE_URL = "http://127.0.0.1:8765"
BASE_URL_ENV = "HERMES_POOL_LLM_BASE_URL"
BASE_URL_ENVS = (
    "HERMES_LLM_URL",
    "HERMES_LLM_BASE_URL",
    "HERMES_POOL_LLM_BASE_URL",
    "HERMES_POOL_LLM_URL",
)
_API_MODES = frozenset({"anthropic_messages", "chat_completions", "codex_responses"})
_ANTHROPIC_PREFIXES = ("claude", "anthropic/", "class:")
_CODEX_RESPONSES_PREFIXES = (
    "gpt-",
    "o1",
    "o3",
    "o4",
    "codex",
    "openai/",
    "grok",
    "xai/",
    "x-ai/",
)
_VENDOR_STRIP_PREFIXES = ("openai/", "xai/", "x-ai/", "anthropic/")


def _merged_pool_section(config: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """Merge ``pool_llm`` and ``hermes_llm`` config sections (``hermes_llm`` takes precedence)."""
    cfg = config or {}
    merged: dict[str, Any] = {}
    for section_name in ("pool_llm", "hermes_llm"):
        raw = cfg.get(section_name)
        if isinstance(raw, Mapping):
            for key, value in raw.items():
                if value is not None and value != "":
                    merged[key] = value
    return merged


def _strip_router_root(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if cleaned.endswith("/v1"):
        cleaned = cleaned[:-3].rstrip("/")
    return cleaned


def normalize_pool_llm_base_url(base_url: str, api_mode: str) -> str:
    """Normalize a non-empty router URL for *api_mode*: root for ``anthropic_messages``, ``<root>/v1`` otherwise."""
    raw = str(base_url or "").strip()
    if not raw:
        return ""
    root = _strip_router_root(raw)
    if not root:
        return ""
    return root if api_mode == "anthropic_messages" else f"{root}/v1"


def normalize_pool_llm_switch_urls(
    provider: Optional[str],
    old_provider: Optional[str],
    base_url: Any,
    agent_base_url: Any,
    anthropic_base_url: Any,
    api_mode: str,
) -> tuple[Any, Any]:
    """Return ``(base_url, effective_base_url)`` for ``switch_model``; preserves non-pool-llm semantics."""
    new_norm = (provider or "").strip().lower()
    old_norm = (old_provider or "").strip().lower()
    effective = base_url
    if not effective and (old_norm == new_norm or (old_norm in POOL_LLM_PROVIDERS and new_norm in POOL_LLM_PROVIDERS)):
        effective = agent_base_url or (anthropic_base_url if new_norm in POOL_LLM_PROVIDERS else "") or ""
    if new_norm in POOL_LLM_PROVIDERS and effective:
        norm = normalize_pool_llm_base_url(str(effective), api_mode)
        return norm, norm
    return base_url, effective


def pool_llm_client_base_url(
    provider: Optional[str],
    api_mode: str,
    *candidates: Any,
    pool_fallback: Any = None,
) -> Any:
    """Pick first truthy URL (falling back to *pool_fallback* for pool-llm) and normalize for *api_mode*."""
    is_pool = (provider or "").strip().lower() in POOL_LLM_PROVIDERS
    items = (*candidates, pool_fallback) if is_pool else candidates
    chosen = next((c for c in items if c), None)
    if is_pool and chosen:
        return normalize_pool_llm_base_url(str(chosen), api_mode)
    return chosen


def pool_llm_base_url(config: Optional[Mapping[str, Any]] = None,
                      env: Optional[Mapping[str, str]] = None) -> str:
    src_env = os.environ if env is None else env
    url = ""
    for env_name in BASE_URL_ENVS:
        candidate = (src_env.get(env_name) or "").strip()
        if candidate:
            url = candidate
            break
    if not url:
        for section_name in ("hermes_llm", "pool_llm"):
            raw_section = (config or {}).get(section_name)
            if isinstance(raw_section, Mapping):
                candidate = str(raw_section.get("base_url") or "").strip()
                if candidate:
                    url = candidate
                    break
    return _strip_router_root(url or DEFAULT_BASE_URL)


def pool_llm_api_mode(model: str, configured: str = "") -> str:
    """Route models across the three router wire surfaces:
    - Claude / anthropic/* / auto / class:* / empty -> ``anthropic_messages`` (``/v1/messages``)
    - GPT / o1/o3/o4 / Codex / openai/* / Grok / xai/* / x-ai/* -> ``codex_responses`` (``/v1/responses``)
    - Everything else (Gemini, google/*, openrouter/*, ...) -> ``chat_completions`` (``/v1/chat/completions``)
    """
    if configured in _API_MODES:
        return configured
    lowered = (model or "").strip().lower()
    if not lowered or lowered == "auto" or lowered.startswith(_ANTHROPIC_PREFIXES):
        return "anthropic_messages"
    if lowered.startswith(_CODEX_RESPONSES_PREFIXES):
        return "codex_responses"
    stripped = lowered
    for prefix in _VENDOR_STRIP_PREFIXES:
        if stripped.startswith(prefix):
            stripped = stripped[len(prefix):]
            break
    if not stripped or stripped == "auto" or stripped.startswith(_ANTHROPIC_PREFIXES):
        return "anthropic_messages"
    if stripped.startswith(_CODEX_RESPONSES_PREFIXES):
        return "codex_responses"
    return "chat_completions"


def _read_token_file(env: Mapping[str, str]) -> str:
    """Read the serve token file only for the live process env or explicit ``HERMES_LLM_TOKEN_FILE``."""
    has_explicit_file = "HERMES_LLM_TOKEN_FILE" in env
    if env is not os.environ and not has_explicit_file:
        return ""
    raw_path = (env.get("HERMES_LLM_TOKEN_FILE") or "").strip()
    if has_explicit_file and not raw_path:
        return ""
    token_path = Path(raw_path).expanduser() if raw_path else (Path.home() / ".config" / "hermes-llm" / "token")
    try:
        if token_path.is_file():
            return token_path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""
    return ""


def _resolve_pool_llm_api_key(
    explicit_api_key: Optional[str],
    section: Mapping[str, Any],
    env: Mapping[str, str],
) -> str:
    if explicit_api_key and explicit_api_key.strip():
        return explicit_api_key.strip()
    configured_key_env = str(section.get("api_key_env") or "").strip()
    if configured_key_env:
        val = (env.get(configured_key_env) or "").strip()
        if val:
            return val
    for env_name in ("HERMES_LLM_TOKEN", "POOL_LLM_API_KEY", "HERMES_POOL_LLM_TOKEN"):
        val = (env.get(env_name) or "").strip()
        if val:
            return val
    file_token = _read_token_file(env)
    if file_token:
        return file_token
    return "no-key-required"


def _sanitize_header_value(value: Any) -> str:
    if value is None:
        return ""
    # Strict printable ASCII (0x20..0x7E): httpx encodes headers as ASCII and rejects e.g. U+2019 in macOS hostnames.
    return "".join(ch for ch in str(value) if 0x20 <= ord(ch) < 0x7F).strip()


def _safe_hostname() -> str:
    try:
        return _sanitize_header_value(socket.gethostname())
    except OSError:
        return ""


def pool_llm_anthropic_kwargs(provider: Optional[str], session_id: Any = "") -> dict[str, str]:
    """Extra ``build_anthropic_client`` kwargs (``session_id``) when *provider* is pool-llm."""
    if (provider or "").strip().lower() in POOL_LLM_PROVIDERS:
        return {"session_id": str(session_id or "")}
    return {}


def merge_pool_llm_default_headers(
    existing: Optional[Mapping[str, Any]],
    provider: Optional[str],
    *,
    session_id: Any = "",
    required: Optional[Mapping[str, str]] = None,
) -> Optional[dict[str, Any]]:
    """Merge route-required + ``pool_llm`` attribution headers without overriding existing keys."""
    merged_required: dict[str, str] = dict(required or {})
    if (provider or "").strip().lower() in POOL_LLM_PROVIDERS:
        for hk, hv in pool_llm_attribution_headers(session_id=str(session_id or "")).items():
            merged_required.setdefault(hk, hv)
    if not merged_required:
        return None
    out: dict[str, Any] = dict(existing or {})
    seen = {k.lower() for k in out}
    for hk, hv in merged_required.items():
        if hk.lower() not in seen:
            out[hk] = hv
            seen.add(hk.lower())
    return out


def pool_llm_attribution_headers(
    env: Optional[Mapping[str, str]] = None,
    *,
    session_id: str = "",
    workload: str = "",
) -> dict[str, str]:
    """Build non-empty ``X-Hermes-*`` attribution headers for pool-llm / hermes-llm requests."""
    src_env = os.environ if env is None else env
    card_id = (
        _sanitize_header_value(src_env.get("HERMES_CARD_ID"))
        or _sanitize_header_value(src_env.get("HERMES_CONTROL_PLANE_CARD_ID"))
    )
    run_id = (
        _sanitize_header_value(src_env.get("HERMES_RUN_ID"))
        or _sanitize_header_value(src_env.get("HERMES_CONTROL_PLANE_RUN_ID"))
    )
    worker_task = _sanitize_header_value(src_env.get("HERMES_KANBAN_WORKER_TASK"))
    card_role = _sanitize_header_value(src_env.get("HERMES_WORKER_CARD_ROLE"))

    resolved_workload = _sanitize_header_value(workload) or _sanitize_header_value(src_env.get("HERMES_WORKLOAD"))
    if not resolved_workload:
        if card_role == "vetter":
            resolved_workload = "vetter"
        elif card_id or worker_task:
            resolved_workload = "worker"

    lane = _sanitize_header_value(src_env.get("HERMES_LANE"))
    sid = _sanitize_header_value(session_id) or _sanitize_header_value(src_env.get("HERMES_SESSION_ID"))
    host = _sanitize_header_value(src_env.get("HERMES_HOST")) or _safe_hostname()

    candidates = (
        ("X-Hermes-Workload", resolved_workload),
        ("X-Hermes-Lane", lane),
        ("X-Hermes-Session-Id", sid),
        ("X-Hermes-Card-Id", card_id),
        ("X-Hermes-Run-Id", run_id),
        ("X-Hermes-Host", host),
    )
    return {key: val for key, val in candidates if val}


def resolve_pool_llm_runtime(explicit_api_key: Optional[str], explicit_base_url: Optional[str],
                             target_model: Optional[str], config: Mapping[str, Any],
                             model_cfg: Mapping[str, Any], env: Optional[Mapping[str, str]] = None
                             ) -> dict[str, Any]:
    src_env = os.environ if env is None else env
    section = _merged_pool_section(config)
    root = _strip_router_root(explicit_base_url or "") if (explicit_base_url or "").strip() else pool_llm_base_url(config, src_env)
    model = str(target_model or model_cfg.get("default") or "auto")
    api_mode = pool_llm_api_mode(model, str(section.get("api_mode") or "").strip())
    api_key = _resolve_pool_llm_api_key(explicit_api_key, section, src_env)
    # The Anthropic SDK appends /v1/messages itself; OpenAI-style clients expect the /v1 root.
    base_url = normalize_pool_llm_base_url(root, api_mode)
    return {"provider": "pool-llm", "api_mode": api_mode, "base_url": base_url, "api_key": api_key,
            "source": "pool-llm", "requested_provider": "pool-llm"}
