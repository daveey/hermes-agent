"""Inference routing through a ``pool-llm`` / ``hermes-llm`` router (``provider: pool-llm``).

The router (``hermes-pool-llm serve`` / ``hermes-llm``) exposes Anthropic ``/v1/messages`` at its
root and OpenAI ``/v1/chat/completions`` + ``/v1/responses`` under ``/v1``, and handles ``class:*``
(``class:fast``, ``class:standard``, ``class:deep``, ``auto``) tier selection, account headroom
scoring, sticky session affinity, interactive reserve, metered spend caps, and single-flight OAuth
refresh centrally in Aurora Postgres.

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
from urllib.parse import urlsplit

POOL_LLM_PROVIDERS = frozenset({"pool-llm", "pool_llm", "poolllm", "hermes-llm", "hermes_llm"})
DEFAULT_BASE_URL = "http://127.0.0.1:8765"
BASE_URL_ENV = "HERMES_POOL_LLM_BASE_URL"
BASE_URL_ENVS = (
    "HERMES_LLM_URL",
    "HERMES_LLM_BASE_URL",
    "HERMES_POOL_LLM_BASE_URL",
    "HERMES_POOL_LLM_URL",
)
BYPASS_ENV = "HERMES_LLM_BYPASS"
CLASS_DEFAULT_CONTEXT_LENGTH = 200_000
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
_KNOWN_VENDOR_HOSTS = frozenset({
    "api.anthropic.com",
    "api.openai.com",
    "chatgpt.com",
    "openrouter.ai",
    "api.x.ai",
    "generativelanguage.googleapis.com",
    "api.deepseek.com",
    "api.groq.com",
    "api.mistral.ai",
    "api.fireworks.ai",
    "api.together.xyz",
    "integrate.api.nvidia.com",
    "dashscope.aliyuncs.com",
    "api.minimax.io",
    "api.minimaxi.com",
    "api.moonshot.ai",
    "api.moonshot.cn",
    "inference-api.nousresearch.com",
})


def is_class_selector(model: Any) -> bool:
    """Return True when *model* is ``auto`` or a ``class:*`` tier selector."""
    if not isinstance(model, str):
        return False
    lowered = model.strip().lower()
    return lowered == "auto" or lowered.startswith("class:")


def pool_llm_bypass_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True when ``HERMES_LLM_BYPASS == '1'`` disables transparent ``hermes-llm`` routing."""
    src_env = os.environ if env is None else env
    return (src_env.get(BYPASS_ENV) or "").strip() == "1"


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


def configured_pool_llm_url(
    config: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Return explicitly configured ``hermes-llm`` root URL from env or config, or ``''`` if unset."""
    src_env = os.environ if env is None else env
    for env_name in BASE_URL_ENVS:
        candidate = (src_env.get(env_name) or "").strip()
        if candidate:
            return _strip_router_root(candidate)
    for section_name in ("hermes_llm", "pool_llm"):
        raw_section = (config or {}).get(section_name)
        if isinstance(raw_section, Mapping):
            candidate = str(raw_section.get("base_url") or "").strip()
            if candidate:
                return _strip_router_root(candidate)
    return ""


def has_hermes_llm_url_env(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True when a ``HERMES_LLM_URL`` (or alias) env var is set and bypass is not enabled."""
    src_env = os.environ if env is None else env
    if pool_llm_bypass_enabled(src_env):
        return False
    return any((src_env.get(env_name) or "").strip() for env_name in BASE_URL_ENVS)


def is_non_pool_explicit_base_url(
    explicit_base_url: Optional[str],
    config: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return True when *explicit_base_url* is non-empty and does not point at the configured ``hermes-llm`` URL."""
    raw = str(explicit_base_url or "").strip()
    if not raw:
        return False
    explicit_root = _strip_router_root(raw)
    if not explicit_root:
        return False
    configured_root = configured_pool_llm_url(config, env)
    if configured_root and explicit_root.lower() == configured_root.lower():
        return False
    return True


_AUTOMATIC_SUBSCRIPTION_CLASSES = frozenset({"auto", "class:fast", "class:standard", "class:deep"})


def coerce_managed_subscription_target(model: Any, config: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Map a legacy concrete model pin (e.g. ``claude-opus-5-5`` from an older session row or
    interactive ``model.default``) to its automatic subscription class when
    ``model_routing.enforce_subscription_only`` is active.

    Explicit non-automatic ``class:*`` selectors (such as paid ``class:carbon``) and disabled
    routing policies return ``None`` so ``enforce_subscription_pool_route`` still fails closed.
    """
    policy = (config or {}).get("model_routing")
    if not isinstance(policy, Mapping) or not policy.get("enforce_subscription_only") or not policy.get("enabled"):
        return None
    norm = str(model or "").strip().lower()
    if not norm or norm in _AUTOMATIC_SUBSCRIPTION_CLASSES or norm.startswith("class:"):
        return None
    bare = norm.rsplit("/", 1)[-1]
    routes = policy.get("routes")
    if isinstance(routes, Mapping):
        for tier in ("deep", "standard", "fast"):
            entries = routes.get(tier)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                route_model = str(entry.get("model") or "").strip().lower()
                if route_model and (route_model == norm or route_model.rsplit("/", 1)[-1] == bare):
                    return f"class:{tier}"
    if any(tok in bare for tok in ("opus", "fable", "astra")):
        return "class:deep"
    if any(tok in bare for tok in ("haiku", "luna", "mini", "flash")):
        return "class:fast"
    if any(tok in bare for tok in ("sonnet", "sol", "grok")):
        return "class:standard"
    return "auto"


def enforce_subscription_pool_route(
    model: Any,
    explicit_base_url: Optional[str],
    config: Optional[Mapping[str, Any]],
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Fence managed agents before any explicit-provider, endpoint or bypass shortcut.

    Automatic classes are subscription-only in the central router. Concrete models
    and paid classes must remain available to unmanaged clients, not managed agents.
    """
    policy = (config or {}).get("model_routing")
    if not isinstance(policy, Mapping) or not policy.get("enforce_subscription_only"):
        return False
    if not policy.get("enabled"):
        raise ValueError("Managed subscription routing is disabled")
    if pool_llm_bypass_enabled(env):
        raise ValueError("Managed subscription routing cannot be bypassed")
    if str(model or "auto").strip().lower() not in _AUTOMATIC_SUBSCRIPTION_CLASSES:
        raise ValueError("Managed subscription routing requires an automatic model class")
    root = _strip_router_root(str(explicit_base_url or ""))
    if root and root != pool_llm_base_url(config, env):
        raise ValueError("Managed subscription routing rejects custom endpoints")
    return True


def should_route_via_pool_llm(
    requested_provider: Optional[str],
    target_model: Optional[str] = None,
    *,
    explicit_base_url: Optional[str] = None,
    config: Optional[Mapping[str, Any]] = None,
    model_cfg: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Decide whether inference execution should route through ``pool-llm`` (``hermes-llm``).

    Routes via ``pool-llm`` when:
    1. *requested_provider* is explicitly in ``POOL_LLM_PROVIDERS`` (``pool-llm`` / ``hermes-llm``), OR
    2. ``HERMES_LLM_URL`` (or alias) is set in *env* (and ``HERMES_LLM_BYPASS != "1"``), OR
    3. The effective model is ``"auto"`` or ``"class:*"`` (and ``HERMES_LLM_BYPASS != "1"``).

    Explicit custom ``--base-url`` overrides aimed at non-``hermes-llm`` servers (e.g. local mock
    test servers) and virtual ``moa`` orchestration presets (for concrete models) stay intact.
    """
    src_env = os.environ if env is None else env
    prov = (requested_provider or "").strip().lower()
    effective_model = str(target_model or (model_cfg or {}).get("default") or "").strip()
    if enforce_subscription_pool_route(effective_model, explicit_base_url, config, src_env):
        return True
    if prov in POOL_LLM_PROVIDERS:
        return True
    if pool_llm_bypass_enabled(src_env):
        return False
    if prov == "moa" and not is_class_selector(effective_model):
        return False
    if is_non_pool_explicit_base_url(explicit_base_url, config, src_env):
        return False
    if has_hermes_llm_url_env(src_env):
        return True
    lowered_model = effective_model.lower()
    if lowered_model.startswith("class:"):
        return True
    if lowered_model == "auto":
        return prov in ({"", "auto"} | POOL_LLM_PROVIDERS) or bool(configured_pool_llm_url(config, src_env))
    return False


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
    return configured_pool_llm_url(config, env) or DEFAULT_BASE_URL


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


def _pytest_real_home_token_blocked(token_path: Path, env: Mapping[str, str]) -> bool:
    """Block reading the real OS user's ``~/.config/hermes-llm/token`` under pytest unless ``HOME`` was redirected."""
    if not (env.get("PYTEST_CURRENT_TEST") or env.get("PYTEST_VERSION") or env.get("HERMES_TEST_ISOLATION")):
        return False
    try:
        import pwd
        get_uid = getattr(os, "getuid", None)
        if get_uid is None:
            return False
        real_home = Path(pwd.getpwuid(get_uid()).pw_dir).resolve()
        return token_path.resolve() == (real_home / ".config" / "hermes-llm" / "token")
    except (ImportError, KeyError, OSError):
        return False


def _read_token_file(env: Mapping[str, str]) -> str:
    """Read the serve token file only for the live process env or explicit ``HERMES_LLM_TOKEN_FILE``."""
    has_explicit_file = "HERMES_LLM_TOKEN_FILE" in env
    if env is not os.environ and not has_explicit_file:
        return ""
    raw_path = (env.get("HERMES_LLM_TOKEN_FILE") or "").strip()
    if has_explicit_file and not raw_path:
        return ""
    token_path = Path(raw_path).expanduser() if raw_path else (Path.home() / ".config" / "hermes-llm" / "token")
    if (env is os.environ or not has_explicit_file) and _pytest_real_home_token_blocked(token_path, env):
        return ""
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


def _is_cron_session_context(src_env: Mapping[str, str], *, check_ctx: bool) -> bool:
    """Return True when executing inside a cron job (ContextVar ``HERMES_CRON_SESSION`` or env)."""
    if check_ctx:
        try:
            from gateway.session_context import get_session_env
            raw = str(get_session_env("HERMES_CRON_SESSION", "") or "").strip().lower()
            return raw in ("1", "true", "yes")
        except ImportError:
            pass
    raw = str(src_env.get("HERMES_CRON_SESSION") or "").strip().lower()
    return raw in ("1", "true", "yes")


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
        elif _is_cron_session_context(src_env, check_ctx=(env is None)):
            resolved_workload = "cron"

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


def resolve_pool_llm_runtime(
    explicit_api_key: Optional[str],
    explicit_base_url: Optional[str],
    target_model: Optional[str],
    config: Optional[Mapping[str, Any]] = None,
    model_cfg: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    src_env = os.environ if env is None else env
    cfg = config or {}
    m_cfg = model_cfg or {}
    enforce_subscription_pool_route(target_model or m_cfg.get("default"), explicit_base_url, cfg, src_env)
    section = _merged_pool_section(cfg)
    root = (
        _strip_router_root(explicit_base_url or "")
        if (explicit_base_url or "").strip()
        else pool_llm_base_url(cfg, src_env)
    )
    model = str(target_model or m_cfg.get("default") or "auto")
    api_mode = pool_llm_api_mode(model, str(section.get("api_mode") or "").strip())
    api_key = _resolve_pool_llm_api_key(explicit_api_key, section, src_env)
    # The Anthropic SDK appends /v1/messages itself; OpenAI-style clients expect the /v1 root.
    base_url = normalize_pool_llm_base_url(root, api_mode)
    return {
        "provider": "pool-llm",
        "api_mode": api_mode,
        "base_url": base_url,
        "api_key": api_key,
        "source": "pool-llm",
        "requested_provider": "pool-llm",
    }


def ensure_pool_llm_turn_runtime(
    model: str,
    runtime_kwargs: Mapping[str, Any],
    config: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> tuple[str, dict[str, Any]]:
    """Keep *runtime_kwargs* wire mode/URL aligned with *model* on ``pool-llm`` or ``class:*`` turns."""
    rt = dict(runtime_kwargs)
    cfg = config or {}
    enforce_subscription_pool_route(model, str(rt.get("base_url") or ""), cfg, env)
    prov = str(rt.get("provider") or "").strip().lower()
    if prov in POOL_LLM_PROVIDERS:
        section = _merged_pool_section(cfg)
        api_mode = pool_llm_api_mode(model, str(section.get("api_mode") or "").strip())
        root = _strip_router_root(str(rt.get("base_url") or "")) or pool_llm_base_url(cfg, env)
        rt["api_mode"] = api_mode
        rt["base_url"] = normalize_pool_llm_base_url(root, api_mode)
        return model, rt
    req_prov = str(rt.get("requested_provider") or prov or "auto")
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), Mapping) else {}
    if should_route_via_pool_llm(
        req_prov,
        model,
        explicit_base_url=str(rt.get("base_url") or "") or None,
        config=cfg,
        model_cfg=model_cfg,
        env=env,
    ):
        resolved = resolve_pool_llm_runtime(None, None, model, cfg, model_cfg, env=env)
        rt.update(resolved, credential_pool=None, command=None, args=[])
    return model, rt


def _safe_load_readonly_config() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config_readonly
        loaded = load_config_readonly()
        return loaded if isinstance(loaded, dict) else {}
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        return {}


def verify_subscription_pool_request(agent: Any, request: Mapping[str, Any]) -> None:
    """Prevent fallback or request middleware from escaping managed class routing."""
    from hermes_cli.config import load_config_readonly
    cfg = load_config_readonly()
    if not enforce_subscription_pool_route(request.get("model", agent.model), agent.base_url, cfg):
        return
    if agent.provider not in POOL_LLM_PROVIDERS or request.get("model", agent.model) != agent.model:
        raise ValueError("Managed subscription request changed its selected route")


def _safe_load_effective_config() -> dict[str, Any]:
    try:
        from hermes_cli.config_effective import load_user_config_effective
        loaded = load_user_config_effective()
        return loaded if isinstance(loaded, dict) else {}
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        return {}


def pool_llm_context_length(model: Any, provider: Optional[str] = None) -> Optional[int]:
    """Return context length for ``class:*`` / ``auto`` selectors or concrete ``pool-llm`` models without probing."""
    if is_class_selector(model):
        return CLASS_DEFAULT_CONTEXT_LENGTH
    if (provider or "").strip().lower() in POOL_LLM_PROVIDERS:
        from agent.model_metadata import get_model_context_length
        return get_model_context_length(str(model or ""), base_url="", provider="")
    return None


def _is_known_vendor_base_url(base_url: Any, provider: Optional[str]) -> bool:
    """Return True when *base_url* is a built-in cloud vendor's stock endpoint (not a custom/mock URL)."""
    raw = str(base_url or "").strip()
    if not raw:
        return False
    host = (urlsplit(raw).hostname or "").strip().lower()
    if host in _KNOWN_VENDOR_HOSTS:
        return True
    try:
        from hermes_cli.providers import get_provider
        pdef = get_provider(str(provider or ""), allow_network=False)
        if pdef is not None and pdef.base_url:
            return _strip_router_root(raw).lower() == _strip_router_root(pdef.base_url).lower()
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        return False
    return False


def switch_model_pool_llm_inputs(
    new_model: Any,
    new_provider: Any,
    api_key: Any,
    base_url: Any,
    api_mode: Any,
) -> tuple[Any, Any, Any, Any]:
    """Rewrite ``AIAgent.switch_model`` target to ``pool-llm`` when transparent ``HERMES_LLM_URL`` / ``class:*`` applies."""
    new_norm = (new_provider or "").strip().lower() if isinstance(new_provider, str) else ""
    cfg = _safe_load_readonly_config()
    enforce_subscription_pool_route(new_model, base_url, cfg)
    if new_norm in POOL_LLM_PROVIDERS:
        return new_provider, api_key, base_url, api_mode
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    explicit_url = None if _is_known_vendor_base_url(base_url, new_provider) else (str(base_url).strip() or None if base_url else None)
    if not should_route_via_pool_llm(
        new_provider,
        str(new_model or "") or None,
        explicit_base_url=explicit_url,
        config=cfg,
        model_cfg=model_cfg,
    ):
        return new_provider, api_key, base_url, api_mode
    rt = resolve_pool_llm_runtime(None, None, str(new_model or "") or None, cfg, model_cfg)
    return "pool-llm", rt["api_key"], rt["base_url"], rt["api_mode"]


def should_keep_pool_llm_on_model_switch(
    current_provider: Optional[str],
    target_model: Optional[str],
    current_base_url: str = "",
) -> bool:
    """Return True when ``/model <name>`` (without ``--provider``) should route onto ``pool-llm``."""
    cur = (current_provider or "").strip().lower()
    if cur in POOL_LLM_PROVIDERS:
        return True
    cfg = _safe_load_readonly_config()
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    explicit_url = current_base_url if (cur in {"custom", "local"} or cur.startswith("custom:")) else None
    return should_route_via_pool_llm(
        current_provider,
        target_model,
        explicit_base_url=explicit_url,
        config=cfg,
        model_cfg=model_cfg,
    )


def resolve_switch_runtime_kwargs(
    current_provider: Optional[str],
    current_base_url: str,
    kwargs: Mapping[str, Any],
) -> dict[str, Any]:
    """Preserve a session-only ``pool-llm`` URL when re-resolving without env/config router pins."""
    out = dict(kwargs)
    req = str(out.get("requested") or "").strip().lower()
    cur = (current_provider or "").strip().lower()
    if req in POOL_LLM_PROVIDERS and cur in POOL_LLM_PROVIDERS and not out.get("explicit_base_url"):
        if current_base_url and not configured_pool_llm_url(_safe_load_readonly_config()):
            out["explicit_base_url"] = current_base_url
    return out


def init_agent_pool_llm_inputs(
    provider: Any,
    model: Any,
    base_url: Any,
    api_key: Any,
    api_mode: Any,
    credential_pool: Any,
    acp_command: Any,
    command: Any,
    acp_args: Any,
    args: Any,
) -> tuple[Any, Optional[str], Any, Any, Any, Any, Any, Any, Any, Any]:
    """Normalize ``AIAgent.__init__`` routing inputs when ``pool-llm``, ``HERMES_LLM_URL``, or ``class:*`` applies."""
    provider_name = provider.strip().lower() if isinstance(provider, str) and provider.strip() else None
    cfg = _safe_load_readonly_config()
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    if not should_route_via_pool_llm(
        provider_name, model, explicit_base_url=base_url, config=cfg, model_cfg=model_cfg,
    ):
        return provider, provider_name, base_url, api_key, api_mode, credential_pool, acp_command, command, acp_args, args
    if provider_name not in POOL_LLM_PROVIDERS or not base_url or not api_key:
        pool_key_arg = api_key if provider_name in POOL_LLM_PROVIDERS else None
        rt = resolve_pool_llm_runtime(pool_key_arg, base_url, model, cfg, model_cfg)
        if rt["api_key"] == "no-key-required" and isinstance(api_key, str) and api_key.strip():
            rt["api_key"] = api_key.strip()
        if provider_name not in POOL_LLM_PROVIDERS:
            return "pool-llm", "pool-llm", rt["base_url"], rt["api_key"], rt["api_mode"], None, None, None, None, None
        base_url = base_url or rt["base_url"]
        api_key = api_key or rt["api_key"]
    return provider, provider_name, base_url, api_key, api_mode, credential_pool, acp_command, command, acp_args, args


def aux_should_route_via_pool_llm(
    provider: Optional[str],
    model: Optional[str],
    *,
    explicit_base_url: Optional[str] = None,
) -> bool:
    """``auxiliary_client`` wrapper passing effective ``config.yaml`` into ``should_route_via_pool_llm``."""
    cfg = _safe_load_effective_config()
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    return should_route_via_pool_llm(
        provider,
        model,
        explicit_base_url=explicit_base_url,
        config=cfg,
        model_cfg=model_cfg,
    )


def aux_pool_llm_session_cache_key(
    provider: str,
    model: Optional[str],
    base_url: Optional[str],
    runtime: Mapping[str, Any],
) -> str:
    """Isolate cached ``auxiliary_client`` instances per ``session_id`` whenever ``pool-llm`` routing applies."""
    runtime_prov = str(runtime.get("provider") or "").strip().lower()
    if (
        provider == "auto"
        or provider in POOL_LLM_PROVIDERS
        or runtime_prov in POOL_LLM_PROVIDERS
        or aux_should_route_via_pool_llm(provider, model, explicit_base_url=base_url)
    ):
        return _sanitize_header_value(runtime.get("session_id")) or _sanitize_header_value(
            os.environ.get("HERMES_SESSION_ID")
        )
    return ""


def resolve_aux_pool_llm_client(req: Any) -> tuple[Any, Optional[str]]:
    """Build an ``auxiliary_client`` sync/async client routed through ``pool-llm`` / ``hermes-llm``."""
    from agent import auxiliary_client as aux
    cfg = _safe_load_effective_config()
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    main_rt_model = str((req.main_runtime or {}).get("model") or "").strip()
    default_aux_model = (
        "class:fast"
        if aux._task_prefers_fast_model(req.task)
        else (main_rt_model or aux._read_main_model_for_aux() or "class:fast")
    )
    target_model = req.model or default_aux_model
    raw_key = req.explicit_api_key if isinstance(req.explicit_api_key, str) else None
    pool_key = raw_key if req.provider in POOL_LLM_PROVIDERS else None
    rt = resolve_pool_llm_runtime(pool_key, req.explicit_base_url, target_model, cfg, model_cfg)
    if rt["api_key"] == "no-key-required" and raw_key and raw_key.strip():
        rt["api_key"] = raw_key.strip()
    api_mode = req.api_mode or pool_llm_api_mode(target_model, str(rt.get("api_mode") or ""))
    base_url = normalize_pool_llm_base_url(rt["base_url"], api_mode)
    api_key = rt["api_key"]
    sid = str((req.main_runtime or {}).get("session_id") or "")
    if api_mode == "anthropic_messages":
        from agent.anthropic_adapter import build_anthropic_client
        sdk = build_anthropic_client(api_key, base_url, provider="pool-llm", session_id=sid)
        client: Any = aux.AnthropicAuxiliaryClient(sdk, target_model, api_key, base_url, is_oauth=False)
    elif api_mode == "codex_responses":
        headers = merge_pool_llm_default_headers(None, "pool-llm", session_id=sid) or {}
        oai = aux._create_openai_client(api_key=api_key, base_url=base_url, default_headers=headers)
        client = oai if req.raw_codex else aux.CodexAuxiliaryClient(oai, target_model)
    else:
        headers = merge_pool_llm_default_headers(None, "pool-llm", session_id=sid) or {}
        client = aux._create_openai_client(api_key=api_key, base_url=base_url, default_headers=headers)
    try:
        client._hermes_aux_effective_provider = "pool-llm"
    except (AttributeError, TypeError):
        pass
    return aux._route_client(req, client, target_model)


def resolve_compression_aux_context_window(
    agent: Any,
    aux_model: str,
    aux_base_url: str,
    aux_api_key: str,
    aux_provider: str,
) -> int:
    """Resolve auxiliary compression context window (200K for ``class:*`` via ``model_metadata``, else catalog/main)."""
    from agent.conversation_compression import (
        _aux_inherits_main_route,
        _configured_compression_context_length,
        _configured_custom_providers,
    )
    from agent.model_metadata import get_model_context_length

    configured = _configured_compression_context_length(agent)
    if configured is None and _aux_inherits_main_route(agent, aux_model, aux_base_url):
        return int(agent.context_compressor.context_length)
    return get_model_context_length(
        aux_model,
        base_url=aux_base_url,
        api_key=aux_api_key,
        config_context_length=configured,
        provider=aux_provider,
        custom_providers=_configured_custom_providers(agent),
    )


def resolve_child_pool_llm_route(
    parent_agent: Any,
    effective_provider: Optional[str],
    effective_model: Optional[str],
    effective_base_url: Optional[str],
    parent_api_key: Any,
    override_api_key: Optional[str],
    override_base_url: Optional[str],
    override_api_mode: Optional[str],
    override_acp_command: Optional[str],
    override_acp_args: Optional[list[str]],
    *,
    override_provider: Optional[str] = None,
    configured_api_mode: Optional[str] = None,
) -> tuple[Optional[str], str, Optional[str], Any, Optional[str], Optional[str], Optional[str], Optional[list[str]], bool]:
    """Normalize child subagent routing fields when ``pool-llm``, ``HERMES_LLM_URL``, or ``class:*`` applies."""
    cfg = _safe_load_effective_config()
    mcfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    enforce_subscription_pool_route(effective_model, override_base_url, cfg)
    override_norm = (override_provider or "").strip().lower()
    if (
        override_base_url
        and override_norm not in POOL_LLM_PROVIDERS
        and is_non_pool_explicit_base_url(override_base_url, cfg)
    ):
        non_pool_prov = effective_provider if override_provider else "custom"
        return (
            non_pool_prov,
            (non_pool_prov or "").strip().lower(),
            effective_base_url,
            parent_api_key,
            override_api_key,
            override_api_mode,
            override_acp_command,
            override_acp_args,
            False,
        )
    parent_provider = (getattr(parent_agent, "provider", None) or "").strip().lower()
    eff_norm = (effective_provider or "").strip().lower()
    if eff_norm not in POOL_LLM_PROVIDERS and should_route_via_pool_llm(
        effective_provider, effective_model, explicit_base_url=override_base_url, config=cfg, model_cfg=mcfg,
    ):
        rt = resolve_pool_llm_runtime(None, override_base_url, effective_model, cfg, mcfg)
        effective_provider = eff_norm = "pool-llm"
        effective_base_url = rt["base_url"]
        parent_api_key = rt["api_key"]
        override_api_key = None
        override_acp_command, override_acp_args = None, []
    if eff_norm not in POOL_LLM_PROVIDERS:
        return (
            effective_provider,
            eff_norm,
            effective_base_url,
            parent_api_key,
            override_api_key,
            override_api_mode,
            override_acp_command,
            override_acp_args,
            False,
        )
    explicit_mode = str(configured_api_mode or "").strip().lower()
    section_mode = str(_merged_pool_section(cfg).get("api_mode") or "").strip()
    api_mode = (
        explicit_mode
        if explicit_mode in _API_MODES
        else pool_llm_api_mode(str(effective_model or ""), section_mode)
    )
    raw_url = effective_base_url or getattr(parent_agent, "_anthropic_base_url", None)
    if not raw_url or not (override_api_key or parent_api_key):
        key_hint = override_api_key or (parent_api_key if parent_provider in POOL_LLM_PROVIDERS else None)
        rt = resolve_pool_llm_runtime(key_hint, raw_url, effective_model, cfg, mcfg)
        raw_url = raw_url or rt["base_url"] or pool_llm_base_url(cfg)
        parent_api_key = override_api_key or parent_api_key or rt["api_key"]
    norm_url = normalize_pool_llm_base_url(str(raw_url), api_mode)
    return (
        effective_provider,
        eff_norm,
        norm_url,
        parent_api_key,
        override_api_key,
        api_mode,
        override_acp_command,
        override_acp_args,
        True,
    )
