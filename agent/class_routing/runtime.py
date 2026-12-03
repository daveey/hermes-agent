"""Class routing's credential boundary: no generic provider/billing fallback."""
from __future__ import annotations

from agent.class_routing.policy import ModelRoutingError
from agent.class_routing.selection import resolve_model_route


def resolve_class_runtime(model, provider, *, config=None, session_id=None,
                          parent_session_id=None, requirements=None, excluded=(), state_path=None,
                          prepare_runtime=None):
    from agent.credential_pool import load_pool
    from hermes_cli import runtime_provider as runtime

    if config is None:
        from hermes_cli.config_effective import load_user_config_effective
        config = load_user_config_effective()
    pools = {}

    def eligible(route):
        from hermes_cli.config import is_provider_enabled
        block = config.get("providers", {}).get(route["provider"], {})
        if not is_provider_enabled(block):
            return False
        key = route["provider"], route["billing"]
        if key not in pools:
            pools[key] = load_pool(route["provider"], allowed_auth_types=
                                  {"oauth"} if route["billing"] == "subscription" else None)
        return pools[key].has_available(model=route["model"])

    failed = list(excluded)
    resolved = {}

    class UnavailableCredential(Exception):
        pass

    def prepare(metadata):
        selected, selected_model = metadata["selected_provider"], metadata["selected_model"]
        runtime._raise_if_provider_disabled(selected)
        pool = pools[selected, metadata["billing_group"]]
        entry = pool.select(model=selected_model)
        if entry is None:
            # Roll back the unready selection before trying another same-class
            # candidate. Never enter the legacy environment-key ladder.
            failed.append((selected, selected_model))
            raise UnavailableCredential
        cfg = {"provider": selected, "default": selected_model}
        resolved.update(runtime._resolve_runtime_from_pool_entry(
            provider=selected, entry=entry, model_cfg=cfg, pool=pool,
            requested_provider=selected, target_model=selected_model))
        verify_class_runtime(resolved, metadata)
        resolved.update(model=selected_model, model_routing=metadata)
        if prepare_runtime is not None:
            prepare_runtime(resolved)

    while True:
        try:
            resolve_model_route(model, provider, config=config, session_id=session_id,
                                parent_session_id=parent_session_id, requirements=requirements,
                                excluded=failed, eligible=eligible, state_path=state_path, prepare=prepare)
            return resolved
        except UnavailableCredential:
            continue


def verify_class_runtime(runtime, metadata):
    """Check the actual credential/transport, not only manifest labels."""
    from agent.class_routing.wire import native_endpoint, verify_endpoint

    if runtime.get("provider") != metadata["selected_provider"] or not runtime.get("api_key"):
        raise ModelRoutingError("Class route resolved to a different provider or an empty credential")
    if metadata["billing_group"] != "subscription":
        return
    pool = runtime.get("credential_pool")
    entry = pool.current() if pool else None
    if entry is None or entry.auth_type != "oauth":
        raise ModelRoutingError("Subscription routing requires an OAuth credential, never a paid API key")
    from hermes_cli.runtime_provider import _pool_entry_api_key
    if runtime["api_key"] != _pool_entry_api_key(entry):
        raise ModelRoutingError("Subscription credential differs from selected OAuth pool entry")
    _, mode, _ = native_endpoint(metadata["selected_provider"])
    verify_endpoint(runtime.get("base_url", ""), metadata["selected_provider"])
    if runtime.get("api_mode") != mode:
        raise ModelRoutingError("Subscription route requires its native provider protocol")
    if metadata["selected_provider"] == "anthropic" and not runtime["api_key"].startswith("sk-ant-oat"):
        raise ModelRoutingError("Anthropic subscription route requires its native OAuth token")