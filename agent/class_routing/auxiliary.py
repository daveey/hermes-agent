"""Subscription-fenced class routing for auxiliary LLM calls and readiness checks.

Only explicit ``class:*`` selectors enter this boundary; concrete/auto auxiliary
configurations continue through ``auxiliary_client`` unchanged. Class requests
use the shared ``agent.class_routing`` allocator and wire transport fence, never
falling through to legacy provider discovery or paid API-key ladders.
"""
from __future__ import annotations

import asyncio
import contextlib
from copy import deepcopy
from functools import wraps
from inspect import signature
from types import SimpleNamespace
from uuid import uuid4

from agent.class_routing.policy import (
    CLASSES,
    ModelRoutingError,
    eligible_routes,
    is_class_selector,
    validate_policy,
)
from agent.class_routing.runtime import resolve_class_runtime
from agent.class_routing.wire import fence_sdk_client

# Tasks whose structured output is only a hint (the caller also parses prose),
# so under class routing they run without forcing ``response_format`` capability.
_BEST_EFFORT_JSON_TASKS = frozenset({"title_generation"})


def _task_extra_body(task: str | None, options: dict) -> dict:
    from agent import auxiliary_client as aux

    extra = dict(aux._get_task_extra_body(task) or {})
    extra.update(options.get("extra_body") or {})
    if task in _BEST_EFFORT_JSON_TASKS:
        extra.pop("response_format", None)
    return extra


def _requirements(task: str | None, options: dict, extra: dict) -> dict:
    from agent import auxiliary_client as aux
    from agent.model_metadata import estimate_request_tokens_rough

    messages = options.get("messages") or []
    vision = bool(options.get("is_vision")) or task == "vision" or any(
        isinstance(block, dict) and block.get("type") in {"image", "image_url", "input_image"}
        for msg in messages
        if isinstance(msg, dict)
        for block in (msg.get("content") if isinstance(msg.get("content"), list) else [])
    )
    context = estimate_request_tokens_rough(
        [m for m in messages if isinstance(m, dict)],
        tools=options.get("tools") or None,
    )
    context += int(options.get("max_tokens") or 4096)
    min_task_ctx = int(aux._task_minimum_context_length(task) or 0)
    return {
        "tools": bool(options.get("tools")),
        "vision": vision,
        "streaming": True,
        "json": bool(extra.get("response_format")),
        "min_context_tokens": max(1, context, min_task_ctx),
    }


def _resolve_requested_selector(task_config: dict, options: dict) -> str | None:
    raw_opt_val = options.get("model")
    raw_opt = str(raw_opt_val).strip() if isinstance(raw_opt_val, str) else ""
    raw_cfg_val = task_config.get("model")
    raw_cfg = str(raw_cfg_val).strip() if isinstance(raw_cfg_val, str) else ""
    requested = raw_cfg if (not raw_opt or raw_opt.lower() == "auto") else raw_opt
    if not requested:
        return None
    if requested.lower().startswith("class:") and not is_class_selector(requested):
        raise ModelRoutingError(f"Malformed model class selector {requested!r}")
    if not is_class_selector(requested):
        return None
    level = requested.removeprefix("class:")
    if level not in CLASSES:
        raise ModelRoutingError(f"Unknown model class {requested!r}")
    return requested


def _class_request(task: str | None, options: dict):
    from agent import auxiliary_client as aux
    from hermes_cli.config_effective import load_user_config_effective

    task_config = aux._get_auxiliary_task_config(task) if task else {}
    runtime = aux._normalize_main_runtime(options.get("main_runtime"))

    requested = _resolve_requested_selector(task_config, options)
    if requested is None:
        return None

    provider, model, base, key, mode = aux._resolve_task_provider_model(
        task,
        options.get("provider"),
        requested,
        options.get("base_url"),
        options.get("api_key"),
    )
    model = str(model or requested).strip()
    provider_norm = str(provider or "").strip().lower()
    overrides = (
        base,
        key,
        mode,
        options.get("api_mode"),
        options.get("api_key"),
        task_config.get("base_url"),
        task_config.get("api_key"),
        task_config.get("key_env"),
        task_config.get("api_key_env"),
    )
    if provider_norm not in ("", "auto") or any(overrides):
        raise ModelRoutingError("Auxiliary class requests require provider auto and no transport overrides")

    extra = _task_extra_body(task, options)
    if set(extra) & {"model", "messages", "tools", "stream", "max_tokens", "max_completion_tokens"}:
        raise ModelRoutingError("Auxiliary class extra_body cannot override request identity or capabilities")

    headers = options.get("extra_headers") or {}
    if {str(k).lower() for k in headers} & {"authorization", "x-api-key", "api-key", "host", "proxy-authorization"}:
        raise ModelRoutingError("Auxiliary class headers cannot override authentication or destination")

    config = deepcopy(load_user_config_effective())
    policy = config.get("model_routing", {})
    validate_policy(policy)
    if not policy.get("enabled"):
        raise ModelRoutingError("Model class routing is disabled")

    owner = runtime.get("session_id") or str(uuid4())
    identity = f"aux:{owner}:{task or 'call'}:{model}"
    requirements = _requirements(task, options, extra)
    return model, identity, requirements, config


def _fence_owner(runtime: dict, config: dict) -> SimpleNamespace:
    metadata = runtime["model_routing"]
    is_sub = metadata.get("billing_group") == "subscription"
    entry_id = runtime.get("credential_pool_entry_id")
    route = (
        {
            "metadata": metadata,
            "config": config,
            "pool": runtime.get("credential_pool"),
            "entry_id": entry_id,
        }
        if is_sub
        else None
    )
    return SimpleNamespace(
        model=runtime["model"],
        provider=runtime["provider"],
        api_mode=runtime["api_mode"],
        api_key=runtime["api_key"],
        base_url=runtime["base_url"],
        _anthropic_api_key=runtime["api_key"],
        _anthropic_base_url=runtime["base_url"],
        _credential_pool=runtime.get("credential_pool"),
        _credential_pool_entry_id=entry_id,
        _subscription_bound_entry_id=entry_id if is_sub else None,
        _subscription_bound_key=runtime["api_key"] if is_sub else None,
        _subscription_class_route=route,
    )


def _client(runtime: dict, config: dict):
    """Construct from the already validated credential and wrap subscription transports with wire fence."""
    from agent import auxiliary_client as aux

    provider, model = runtime["provider"], runtime["model"]
    key, base = runtime["api_key"], runtime["base_url"]
    owner = _fence_owner(runtime, config)

    if runtime["api_mode"] == "anthropic_messages":
        from agent.anthropic_adapter import build_anthropic_client

        sdk = fence_sdk_client(owner, build_anthropic_client(key, base))
        return aux.AnthropicAuxiliaryClient(
            sdk, model, key, base, is_oauth=key.startswith("sk-ant-oat")
        )
    if provider in {"openai-codex", "xai-oauth"}:
        if provider == "openai-codex":
            headers = aux._codex_cloudflare_headers(key, base_url=base)
        else:
            from tools.xai_http import hermes_xai_default_headers

            headers = hermes_xai_default_headers()
        sdk = fence_sdk_client(
            owner, aux._create_openai_client(api_key=key, base_url=base, default_headers=headers)
        )
        return aux.CodexAuxiliaryClient(sdk, model)

    client, resolved = aux.resolve_provider_client(
        provider,
        model,
        explicit_api_key=key,
        explicit_base_url=base,
        api_mode=runtime["api_mode"],
    )
    if client is None or resolved != model:
        raise ModelRoutingError("Auxiliary class client did not preserve the selected route")
    return client


def _peek_sticky_route(identity: str, level: str) -> tuple[str, str] | None:
    from hermes_constants import get_hermes_home

    from agent.class_routing.state import RoutingState

    meta = None
    with contextlib.suppress(Exception):
        meta = RoutingState(get_hermes_home() / "model-routing.sqlite3").peek(identity, level)
    if meta:
        prov, mod = meta.get("selected_provider"), meta.get("selected_model")
        if prov and mod:
            return (str(prov), str(mod))
    return None


def _resolve_aux_runtime(
    model: str,
    identity: str,
    requirements: dict,
    config: dict,
    failed: list,
    *,
    state_path: str | None = None,
) -> dict:
    from hermes_cli.runtime_provider import frozen_runtime_config

    level = model.removeprefix("class:")
    with frozen_runtime_config(config):
        try:
            return resolve_class_runtime(
                model,
                "auto",
                config=config,
                session_id=identity,
                requirements=requirements,
                excluded=failed,
                state_path=state_path,
            )
        except ModelRoutingError as exc:
            if "Sticky route is no longer eligible" not in str(exc) or state_path == ":memory:":
                raise
            stale = _peek_sticky_route(identity, level)
            if stale is None or stale in failed:
                raise
            failed.append(stale)
            return resolve_class_runtime(
                model,
                "auto",
                config=config,
                session_id=identity,
                requirements=requirements,
                excluded=failed,
                state_path=state_path,
            )


def _prepare(task: str | None, options: dict, request: tuple, failed: list):
    from agent import auxiliary_client as aux

    model, identity, requirements, config = request
    runtime = _resolve_aux_runtime(model, identity, requirements, config, failed)
    client = _client(runtime, config)
    extra = _task_extra_body(task, options)
    kwargs = aux._build_call_kwargs(
        runtime["provider"],
        runtime["model"],
        options["messages"],
        temperature=options.get("temperature"),
        max_tokens=options.get("max_tokens"),
        tools=options.get("tools"),
        timeout=aux._effective_aux_timeout(task, options.get("timeout")),
        extra_body=extra,
        reasoning_config=options.get("reasoning_config"),
        base_url=runtime["base_url"],
        task=task,
        no_progress_timeout=(
            aux._get_task_no_progress_timeout(task)
            if isinstance(client, aux.CodexAuxiliaryClient)
            else None
        ),
    )
    if options.get("extra_headers"):
        kwargs["extra_headers"] = dict(options["extra_headers"])
    aux._set_relay_auxiliary_route(runtime["provider"], runtime["model"], runtime["api_mode"])
    info = options.get("route_info")
    if isinstance(info, dict):
        info.update(runtime["model_routing"], provider=runtime["provider"], model=runtime["model"])
    return runtime, client, kwargs


def _unwrap_model_routing_error(exc: BaseException) -> ModelRoutingError | None:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ModelRoutingError):
            return cur
        cur = cur.__cause__ or cur.__context__
    return None


def _provider_error(exc: BaseException) -> BaseException:
    failure = getattr(exc, "failure", None)
    error = getattr(failure, "error", None)
    return error if isinstance(error, BaseException) else exc


def _classify(runtime: dict, client, exc: BaseException):
    from agent import auxiliary_client as aux
    from agent import auxiliary_error_policy as aux_errors

    if isinstance(exc, aux_errors.Failure):
        return exc
    return aux._classify_failure(
        exc,
        runtime.get("provider"),
        client,
        runtime.get("model"),
        runtime.get("base_url"),
    )


def _recover_class_pool(runtime: dict, failure, attempted: set) -> bool:
    from agent import auxiliary_error_policy as aux_errors
    from agent.credential_pool_model_cooldowns import pool_failure_reason
    from agent.error_classifier import FailoverReason

    verdict, error = failure.verdict, failure.error
    pool = runtime.get("credential_pool")
    if pool is None:
        return False
    api_key = runtime.get("api_key")
    entry_id = runtime.get("credential_pool_entry_id")
    if not entry_id and api_key and callable(getattr(pool, "entry_id_for_api_key", None)):
        entry_id = pool.entry_id_for_api_key(api_key)
    if not entry_id and callable(getattr(pool, "current", None)):
        entry = pool.current()
        entry_id = getattr(entry, "id", None)
    if not entry_id:
        return False

    def _rotate(default_status: int) -> bool:
        from agent.agent_runtime_helpers import extract_api_error_context  # heavy: not on the aux import path

        if not hasattr(pool, "mark_exhausted_and_rotate"):
            return False
        rot_key = (runtime["provider"], runtime["model"], entry_id, "rotate")
        if rot_key in attempted:
            return False
        attempted.add(rot_key)
        status = verdict.status_code if verdict.status_code is not None else default_status
        error_ctx: dict[str, object] = dict(extract_api_error_context(error) or {})
        error_ctx.setdefault("message", str(error))
        if verdict.status_code is not None:
            error_ctx.setdefault("status_code", verdict.status_code)
        return (
            pool.mark_exhausted_and_rotate(
                status_code=status,
                credential_id=entry_id,
                model=runtime["model"],
                failure_reason=pool_failure_reason(
                    verdict.reason, verdict.error_context, verdict.billing_unverified
                ),
                error_context=error_ctx,
            )
            is not None
        )

    if aux_errors.auth_refresh(verdict):
        ref_key = (runtime["provider"], runtime["model"], entry_id, "refresh")
        if ref_key not in attempted:
            if callable(getattr(pool, "try_refresh_matching", None)):
                attempted.add(ref_key)
                if pool.try_refresh_matching(api_key_hint=api_key, credential_id=entry_id) is not None:
                    return True
            elif callable(getattr(pool, "try_refresh_current", None)):
                attempted.add(ref_key)
                if pool.try_refresh_current() is not None:
                    return True
        return _rotate(401)

    if not verdict.should_rotate_credential:
        return False
    default_code = (
        402
        if aux_errors.benches_provider(verdict)
        else 400
        if verdict.reason is FailoverReason.model_entitlement
        else 429
    )
    return _rotate(default_code)


def _recover(runtime: dict, client, exc: BaseException, attempted: set, failed: list) -> BaseException | None:
    from agent import auxiliary_error_policy as aux_errors

    raw = _provider_error(exc)
    fence_err = _unwrap_model_routing_error(raw)
    if fence_err is not None:
        return fence_err
    failure = _classify(runtime, client, exc)
    if _recover_class_pool(runtime, failure, attempted):
        return None
    if aux_errors.fallback_label(failure) is None:
        return failure.error
    failed.append((runtime["provider"], runtime["model"]))
    return None


def _unwrap_fenced_http_client(http_client):
    if http_client is None:
        return None

    def _unwrap(transport):
        for _ in range(4):
            if "_subscription_fence_owner" in getattr(transport, "__dict__", {}) and hasattr(transport, "transport"):
                transport = transport.transport
            else:
                break
        return transport

    mounts = getattr(http_client, "_mounts", None) or {}
    return SimpleNamespace(
        _transport=_unwrap(getattr(http_client, "_transport", None)),
        _mounts={k: _unwrap(v) for k, v in mounts.items()},
    )


def _shutdown_abandoned_sockets(client) -> None:
    with contextlib.suppress(Exception):
        from agent.agent_runtime_helpers import force_close_tcp_sockets

        sdk = getattr(client, "_real_client", client)
        raw_http = getattr(sdk, "_client", None)
        target = SimpleNamespace(_client=_unwrap_fenced_http_client(raw_http)) if raw_http is not None else sdk
        force_close_tcp_sockets(target)


def _complete(task: str | None, runtime: dict, client, kwargs: dict):
    from agent import auxiliary_client as aux

    return aux._validate_llm_response(
        aux._relay_sync_completion(
            client,
            kwargs,
            provider=runtime["provider"],
            api_mode=runtime["api_mode"],
            create=lambda req_kw: aux._create_with_progress(
                client,
                req_kw,
                task,
                force_stream=aux._provider_requires_stream(runtime["provider"], runtime["base_url"]),
                provider=runtime["provider"],
            ),
        ),
        task,
        provider=runtime["provider"],
        base_url=runtime["base_url"],
        client=client, requested_model=kwargs.get("model"),
    )


def _stream(task: str | None, runtime: dict, client, kwargs: dict, options: dict):
    from agent import auxiliary_client as aux

    abandoned = False
    try:
        if aux._client_streams_internally(client):
            response = _complete(task, runtime, client, kwargs)
            choice = response.choices[0]
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        index=0,
                        delta=choice.message,
                        finish_reason=choice.finish_reason,
                    )
                ],
                model=runtime["model"],
                usage=getattr(response, "usage", None),
            )
            return
        req_kw = dict(kwargs, stream=True)
        if options.get("stream_options"):
            req_kw["stream_options"] = options["stream_options"]
        yield from aux._relay_sync_stream(
            client,
            req_kw,
            provider=runtime["provider"],
            api_mode=runtime["api_mode"],
        )
    except aux.AuxiliaryExplicitCancellation:
        abandoned = True
        _shutdown_abandoned_sockets(client)
        raise
    finally:
        if not abandoned:
            aux._close_cached_client(client, close_async=True)


def _stream_with_recovery(task: str | None, options: dict, request: tuple):
    failed: list = []
    attempted: set = set()
    while True:
        runtime, client, kwargs = _prepare(task, options, request, failed)
        delivered = False
        stream = _stream(task, runtime, client, kwargs, options)
        terminal: BaseException | None = None
        try:
            for chunk in stream:
                delivered = True
                yield chunk
            return
        except Exception as exc:  # health: allow BLE001 -- classified once, then recovered or re-raised below
            terminal = _provider_error(exc) if delivered else _recover(runtime, client, exc, attempted, failed)
        finally:
            with contextlib.suppress(Exception):
                stream.close()
        if terminal is not None:
            raise terminal


def class_routed_sync(callback):
    @wraps(callback)
    def wrapped(task=None, **options):
        from agent import auxiliary_client as aux

        request = _class_request(task, options)
        if request is None:
            return callback(task, **options)
        if options.get("stream"):
            return _stream_with_recovery(task, options, request)
        failed: list = []
        attempted: set = set()
        while True:
            runtime, client, kwargs = _prepare(task, options, request, failed)
            terminal: BaseException | None = None
            abandoned = False
            try:
                return _complete(task, runtime, client, kwargs)
            except aux.AuxiliaryExplicitCancellation:
                abandoned = True
                _shutdown_abandoned_sockets(client)
                raise
            except Exception as exc:  # health: allow BLE001 -- classified once, then recovered or re-raised below
                terminal = _recover(runtime, client, exc, attempted, failed)
            finally:
                if not abandoned:
                    aux._close_cached_client(client, close_async=True)
            if terminal is not None:
                raise terminal

    return wrapped


def class_routed_async(callback):
    @wraps(callback)
    async def wrapped(task=None, **options):
        from agent import auxiliary_client as aux

        request = _class_request(task, options)
        if request is None:
            return await callback(task, **options)
        failed: list = []
        attempted: set = set()
        while True:
            runtime, sync_client, kwargs = _prepare(task, options, request, failed)
            client, _ = aux._to_async_client(sync_client, runtime["model"])
            terminal: BaseException | None = None
            abandoned = False
            try:
                async def create(req_kw):
                    return await aux._acreate_with_progress(
                        client,
                        req_kw,
                        task,
                        force_stream=aux._provider_requires_stream(
                            runtime["provider"], runtime["base_url"]
                        ),
                        provider=runtime["provider"],
                    )

                raw_resp = await aux._relay_async_completion(
                    client,
                    kwargs,
                    provider=runtime["provider"],
                    api_mode=runtime["api_mode"],
                    create=create,
                )
                return await asyncio.to_thread(
                    aux._validate_llm_response,
                    raw_resp,
                    task,
                    provider=runtime["provider"],
                    base_url=runtime["base_url"],
                    client=sync_client, requested_model=kwargs.get("model"),
                )
            except (asyncio.CancelledError, aux.AuxiliaryExplicitCancellation):
                abandoned = True
                if getattr(client, "_real_client", None) is not sync_client:
                    _shutdown_abandoned_sockets(client)
                _shutdown_abandoned_sockets(sync_client)
                raise
            except Exception as exc:  # health: allow BLE001 -- classified once, then recovered or re-raised below
                terminal = _recover(runtime, sync_client, exc, attempted, failed)
            finally:
                if not abandoned:
                    if getattr(client, "_real_client", None) is not sync_client:
                        aux._close_cached_client(client, close_async=True)
                    aux._close_cached_client(sync_client, close_async=True)
            if terminal is not None:
                raise terminal

    return wrapped


class DeferredClassClient:
    """Facade returned by ``get_text_auxiliary_client`` / ``resolve_vision_provider_client`` for ``class:*`` tasks."""

    HERMES_SKIP_TRANSPORT_WRAP = True
    HERMES_ASYNC_CLIENT = staticmethod(
        lambda c: DeferredClassClient(c.task, c.model, c.main_runtime, async_mode=True)
    )

    def __init__(self, task: str | None, model: str, main_runtime: dict | None, async_mode: bool = False):
        self.task = task
        self.model = model
        self.main_runtime = main_runtime
        self.async_mode = async_mode
        self.base_url = ""
        self.api_key = ""
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, *, model=None, **kwargs):
        from agent import auxiliary_client as aux

        if model not in (None, self.model):
            raise ModelRoutingError("A class auxiliary client cannot switch to a concrete model")
        if "max_completion_tokens" in kwargs:
            if "max_tokens" in kwargs:
                raise ModelRoutingError("Specify only one output token limit")
            kwargs["max_tokens"] = kwargs.pop("max_completion_tokens")
        if "response_format" in kwargs:
            kwargs["extra_body"] = dict(
                kwargs.get("extra_body") or {},
                response_format=kwargs.pop("response_format"),
            )
        callback = aux.async_call_llm if self.async_mode else aux.call_llm
        signature(callback).bind(
            self.task,
            model=self.model,
            provider="auto",
            main_runtime=self.main_runtime,
            **kwargs,
        )
        return callback(
            self.task,
            model=self.model,
            provider="auto",
            main_runtime=self.main_runtime,
            **kwargs,
        )

    def close(self) -> None:
        return None


def class_readiness(callback):
    @wraps(callback)
    def wrapped(task: str = "", *, main_runtime: dict | None = None):
        request = _class_request(task or None, {"main_runtime": main_runtime})
        if request is None:
            return callback(task, main_runtime=main_runtime)
        model, _, requirements, config = request
        _resolve_aux_runtime(model, "aux-readiness", requirements, config, [], state_path=":memory:")
        return DeferredClassClient(task or None, model, main_runtime), model

    return wrapped


def class_vision_readiness(callback):
    parameters = signature(callback)

    @wraps(callback)
    def wrapped(*args, **kwargs):
        options = dict(parameters.bind(*args, **kwargs).arguments)
        options["is_vision"] = True
        request = _class_request("vision", options)
        if request is None:
            return callback(*args, **kwargs)
        model, _, requirements, config = request
        _resolve_aux_runtime(model, "aux-readiness", requirements, config, [], state_path=":memory:")
        client = DeferredClassClient(
            "vision",
            model,
            options.get("main_runtime"),
            async_mode=bool(options.get("async_mode", False)),
        )
        return "auto", client, model

    return wrapped


def class_compression_context_window(aux_model: str, *, config: dict | None = None) -> int:
    """Return attested max context window across provisioned subscription routes for ``class:*``."""
    from agent.credential_pool import load_pool
    from hermes_cli.config import is_provider_enabled
    from hermes_cli.config_effective import load_user_config_effective

    if not is_class_selector(aux_model):
        return 0
    level = aux_model.removeprefix("class:")
    cfg = config if config is not None else load_user_config_effective()
    policy = cfg.get("model_routing", {})
    validate_policy(policy)
    if level not in CLASSES or not policy.get("enabled"):
        raise ModelRoutingError("Invalid or disabled class context request")

    pools: dict[str, object] = {}

    def _provisioned(route: dict) -> bool:
        prov = route["provider"]
        if not is_provider_enabled(cfg.get("providers", {}).get(prov, {})):
            return False
        if prov not in pools:
            pools[prov] = load_pool(prov, allowed_auth_types={"oauth"})
        p = pools[prov]
        if callable(getattr(p, "entries", None)):
            return any(
                getattr(e, "auth_type", None) == "oauth" and getattr(e, "last_status", None) != "dead"
                for e in p.entries()
            )
        if hasattr(p, "has_credentials"):
            return bool(p.has_credentials())
        return bool(p.has_available(model=route["model"]))

    routes = [
        r
        for r in eligible_routes(policy, level, {"streaming": True, "min_context_tokens": 1}, eligible=_provisioned)
        if r.get("billing") == "subscription"
    ]
    return max((int(r.get("capabilities", {}).get("context_tokens", 0)) for r in routes), default=0)


def resolve_compression_aux_context(
    agent,
    aux_model: str,
    aux_base_url: str,
    aux_api_key: str,
    aux_provider: str,
) -> int:
    """Resolve auxiliary compression context window (attested routes for ``class:*``, else catalog/main)."""
    from agent.conversation_compression import (
        _aux_inherits_main_route,
        _configured_compression_context_length,
        _configured_custom_providers,
    )
    from agent.model_metadata import get_model_context_length

    configured = _configured_compression_context_length(agent)
    if configured is None and is_class_selector(aux_model):
        return class_compression_context_window(aux_model)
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
