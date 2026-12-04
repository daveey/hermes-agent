"""Resolve finite gateway routes before client construction, without legacy fallback."""
from copy import deepcopy

from agent.class_routing.policy import ModelRoutingError, eligible_routes, is_class_selector, validate_policy
from agent.class_routing.runtime import resolve_class_runtime, verify_class_runtime


def managed(config):
    policy = config.get('model_routing', {})
    if not isinstance(policy, dict):
        raise ModelRoutingError('model_routing must be a mapping')
    return bool(policy.get('enforce_subscription_only'))


def deferred(model, provider, config):
    """Do not authenticate auto/OpenRouter while the model is still a class marker."""
    if is_class_selector(model) or managed(config):
        return {'provider': provider or 'auto', 'requested_provider': provider or 'auto'}
    return None


def resolve_gateway_route(model, runtime, config, session_id, *, parent_session_id=None):
    """Called after session/one-turn precedence with the executing durable session id."""
    if not (is_class_selector(model) or managed(config)):
        return model, runtime
    config = deepcopy(config)
    policy = config.get('model_routing', {})
    validate_policy(policy)
    if not policy.get('enabled'):
        raise ModelRoutingError('Model class routing is disabled')
    provider = runtime.get('requested_provider') or runtime.get('provider') or 'auto'
    selector = model
    if not is_class_selector(model):
        matches = [(level, route) for level in policy.get('routes', {})
                   for route in eligible_routes(policy, level)
                   if route['billing'] == 'subscription' and route['model'] == model
                   and provider in ('auto', route['provider'])]
        if len(matches) != 1:
            raise ModelRoutingError('Managed subscription policy rejects unregistered or ambiguous concrete pin')
        level, route = matches[0]
        policy['routes'] = {level: [route]}
        selector, provider = 'class:' + level, 'auto'
    requirements = {'tools': True, 'streaming': True, 'min_context_tokens': 1}
    context = (config.get('model') or {}).get('context_length')
    if context:
        requirements['min_context_tokens'] = int(context)
    from hermes_cli.runtime_provider import frozen_runtime_config
    with frozen_runtime_config(config):
        resolved = resolve_class_runtime(selector, provider, config=config,
                                         session_id=session_id, parent_session_id=parent_session_id,
                                         requirements=requirements)
    selected_model = resolved.pop('model')
    metadata = resolved.pop('model_routing')
    entry_id = resolved.pop('credential_pool_entry_id', None)
    resolved['_class_route'] = {
        'metadata': metadata,
        'config': config,
        'pool': resolved.get('credential_pool'),
        'entry_id': entry_id,
    }
    return selected_model, resolved


def _active_key(agent):
    if getattr(agent, 'provider', None) == 'anthropic' and hasattr(agent, '_anthropic_api_key'):
        return agent._anthropic_api_key
    return getattr(agent, 'api_key', None)


def _active_base_url(agent):
    if getattr(agent, 'provider', None) == 'anthropic' and hasattr(agent, '_anthropic_base_url'):
        return agent._anthropic_base_url
    return getattr(agent, 'base_url', None)


def _swap_to_subscription_entry(agent, entry, metadata) -> bool:
    """Adopt verified OAuth pool *entry* onto *agent*; False when unchanged or refused."""
    from agent.class_routing.runtime import _entry_api_key
    from agent.class_routing.wire import verify_endpoint

    if getattr(entry, 'auth_type', None) != 'oauth':
        return False
    new_key = _entry_api_key(entry)
    if not new_key:
        return False
    provider = metadata['selected_provider']
    if provider == 'anthropic' and not new_key.startswith('sk-ant-oat'):
        return False
    cand_base = (
        getattr(entry, 'runtime_base_url', None)
        or getattr(entry, 'base_url', None)
        or _active_base_url(agent)
    )
    verify_endpoint(cand_base or '', provider)
    swap = getattr(agent, '_swap_credential', None)
    if not callable(swap):
        return False
    old_key = _active_key(agent)
    if swap(entry) is False:
        return False
    if _active_key(agent) != new_key:
        return False
    if provider == 'anthropic' and callable(getattr(agent, '_move_anthropic_token_holders', None)):
        agent._move_anthropic_token_holders(str(old_key or ''), new_key)
    agent._subscription_bound_key = new_key
    agent._subscription_bound_entry_id = getattr(entry, 'id', None)
    return True


def _sync_agent_bound_subscription_credential(agent, route, *, from_bind=False):
    if not route:
        return
    metadata = route.get('metadata') or {}
    if metadata.get('billing_group') != 'subscription':
        return
    from agent.class_routing.runtime import _entry_api_key

    cur_key = _active_key(agent)
    pool = getattr(agent, '_credential_pool', None)
    prev_bound_key = getattr(agent, '_subscription_bound_key', None)
    bound_id = (
        getattr(agent, '_subscription_bound_entry_id', None)
        or getattr(agent, '_credential_pool_entry_id', None)
        or route.get('entry_id')
    )

    if from_bind and prev_bound_key and cur_key == prev_bound_key:
        route_pool = route.get('pool')
        if route_pool is not None and callable(getattr(route_pool, 'entries', None)):
            route_entries = list(route_pool.entries())
            bound_in_route = (
                next(
                    (
                        e for e in route_entries
                        if getattr(e, 'id', None) == bound_id
                        and getattr(e, 'auth_type', None) == 'oauth'
                        and getattr(e, 'last_status', None) != 'dead'
                    ),
                    None,
                )
                if bound_id else None
            )
            cur_in_route = next(
                (
                    e for e in route_entries
                    if _entry_api_key(e) == cur_key
                    and getattr(e, 'auth_type', None) == 'oauth'
                    and getattr(e, 'last_status', None) != 'dead'
                ),
                None,
            )
            if bound_in_route is not None and _entry_api_key(bound_in_route) != cur_key:
                if _swap_to_subscription_entry(agent, bound_in_route, metadata):
                    agent._credential_pool = route_pool
                    pool = route_pool
                    cur_key = _active_key(agent)
            elif bound_in_route is None and cur_in_route is None:
                route_selected = next(
                    (
                        e for e in route_entries
                        if getattr(e, 'id', None) == route.get('entry_id')
                        and getattr(e, 'auth_type', None) == 'oauth'
                    ),
                    None,
                )
                if route_selected is not None and _swap_to_subscription_entry(agent, route_selected, metadata):
                    agent._credential_pool = route_pool
                    pool = route_pool
                    cur_key = _active_key(agent)
            elif cur_in_route is not None:
                agent._credential_pool = route_pool
                pool = route_pool
                agent._subscription_bound_entry_id = getattr(cur_in_route, 'id', None)

    if pool is not None and callable(getattr(pool, 'entries', None)):
        entries = list(pool.entries())
        matched = next(
            (e for e in entries if _entry_api_key(e) == cur_key and getattr(e, 'auth_type', None) == 'oauth'),
            None,
        )
        if matched is None and callable(getattr(pool, 'current', None)):
            cur_entry = pool.current()
            if (
                cur_entry is not None
                and getattr(cur_entry, 'auth_type', None) == 'oauth'
                and _entry_api_key(cur_entry) == cur_key
            ):
                matched = cur_entry
        if matched is not None:
            agent._subscription_bound_key = cur_key
            agent._subscription_bound_entry_id = getattr(matched, 'id', None) or route.get('entry_id')
        elif cur_key and cur_key == getattr(agent, '_subscription_bound_key', None):
            target_id = (
                getattr(agent, '_subscription_bound_entry_id', None)
                or getattr(agent, '_credential_pool_entry_id', None)
            )
            bound_entry = (
                next((e for e in entries if getattr(e, 'id', None) == target_id), None)
                if target_id else None
            )
            if (
                bound_entry is not None
                and getattr(bound_entry, 'auth_type', None) == 'oauth'
                and _entry_api_key(bound_entry)
                and _entry_api_key(bound_entry) != cur_key
            ):
                _swap_to_subscription_entry(agent, bound_entry, metadata)
    elif pool is not None and callable(getattr(pool, 'current', None)):
        cur_entry = pool.current()
        if (
            cur_entry is not None
            and getattr(cur_entry, 'auth_type', None) == 'oauth'
            and _entry_api_key(cur_entry) == cur_key
        ):
            agent._subscription_bound_key = cur_key
            agent._subscription_bound_entry_id = getattr(cur_entry, 'id', None) or route.get('entry_id')


def bind_agent(agent, route):
    """Keep the pre-send fence and an empty fallback chain on fresh and reused agents."""
    agent._subscription_class_route = route
    if route:
        agent._fallback_chain = []
        agent._fallback_model = None
        _sync_agent_bound_subscription_credential(agent, route, from_bind=True)
        verify_agent_request(agent, {'model': agent.model}, sync_bound=False)
    else:
        if hasattr(agent, '_subscription_bound_key'):
            agent._subscription_bound_key = None
        if hasattr(agent, '_subscription_bound_entry_id'):
            agent._subscription_bound_entry_id = None


def refresh_anthropic(agent):
    """Refresh only within the approved OAuth pool, never an environment API-key ladder."""
    from agent.credential_pool import load_pool
    from hermes_cli.runtime_provider import _resolve_runtime_from_pool_entry
    metadata = agent._subscription_class_route['metadata']
    pool = load_pool('anthropic', allowed_auth_types={'oauth'})
    entry = pool.select(model=agent.model)
    if entry is None:
        raise ModelRoutingError('Subscription OAuth pool is unavailable')
    runtime = _resolve_runtime_from_pool_entry(
        provider='anthropic', entry=entry, model_cfg={'provider': 'anthropic', 'default': agent.model},
        pool=pool, requested_provider='anthropic', target_model=agent.model)
    runtime['credential_pool_entry_id'] = getattr(entry, 'id', None)
    verify_class_runtime(runtime, metadata)
    if runtime['api_key'] == agent._anthropic_api_key:
        agent._credential_pool = pool
        agent._subscription_bound_key = runtime['api_key']
        agent._subscription_bound_entry_id = getattr(entry, 'id', None)
        return False
    old_key = getattr(agent, '_anthropic_api_key', None)
    swapped = agent._swap_credential(entry)
    if swapped:
        if callable(getattr(agent, '_move_anthropic_token_holders', None)):
            agent._move_anthropic_token_holders(str(old_key or ''), runtime['api_key'])
        agent._credential_pool = pool
        agent._subscription_bound_key = runtime['api_key']
        agent._subscription_bound_entry_id = getattr(entry, 'id', None)
    return swapped


def verify_agent_request(agent, request, *, sync_bound=True):
    """Never let credential rotation, fallback or middleware escape the selected subscription."""
    if is_class_selector(request.get('model', getattr(agent, 'model', None))):
        raise ModelRoutingError('Unresolved model class cannot be sent to a provider')
    route = getattr(agent, '_subscription_class_route', None)
    if not route:
        return
    metadata = route['metadata']
    if (request.get('model', agent.model), agent.provider) != (
            metadata['selected_model'], metadata['selected_provider']):
        raise ModelRoutingError('Subscription request changed selected route identity')
    if sync_bound:
        _sync_agent_bound_subscription_credential(agent, route)
    verify_class_runtime({
        'provider': agent.provider,
        'api_key': _active_key(agent),
        'base_url': _active_base_url(agent),
        'api_mode': agent.api_mode,
        'credential_pool': agent._credential_pool,
        'credential_pool_entry_id': (
            getattr(agent, '_subscription_bound_entry_id', None)
            or getattr(agent, '_credential_pool_entry_id', None)
        ),
        'bound_oauth_key': getattr(agent, '_subscription_bound_key', None),
    }, metadata)
