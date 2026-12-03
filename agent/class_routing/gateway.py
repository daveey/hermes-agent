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


def resolve_gateway_route(model, runtime, config, session_id):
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
                                         session_id=session_id, requirements=requirements)
    selected_model = resolved.pop('model')
    metadata = resolved.pop('model_routing')
    resolved['_class_route'] = {'metadata': metadata, 'config': config}
    return selected_model, resolved


def bind_agent(agent, route):
    """Keep the pre-send fence and an empty fallback chain on fresh and reused agents."""
    agent._subscription_class_route = route
    if route:
        agent._fallback_chain = []
        agent._fallback_model = None
        verify_agent_request(agent, {'model': agent.model})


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
    verify_class_runtime(runtime, metadata)
    agent._credential_pool = pool
    if runtime['api_key'] == agent._anthropic_api_key:
        return False
    return agent._swap_credential(entry)


def verify_agent_request(agent, request):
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
    verify_class_runtime({'provider': agent.provider, 'api_key': (agent._anthropic_api_key if agent.provider == 'anthropic'
                                      and hasattr(agent, '_anthropic_api_key') else agent.api_key),
                          'base_url': (agent._anthropic_base_url if agent.provider == 'anthropic'
                                       and hasattr(agent, '_anthropic_base_url') else agent.base_url), 'api_mode': agent.api_mode,
                          'credential_pool': agent._credential_pool}, metadata)
