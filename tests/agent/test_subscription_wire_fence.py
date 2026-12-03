"""Subscription identity must survive the actual native SDK's final serialization."""
import json
from types import SimpleNamespace

import httpx
import pytest

from agent.class_routing.gateway import bind_agent
from agent.class_routing.policy import ModelRoutingError
from agent.class_routing.runtime import verify_class_runtime


def native_agent():
    token = 'sk-ant-' + 'oat-fixture'
    entry = SimpleNamespace(auth_type='oauth', access_token=token, runtime_api_key=token)
    pool = SimpleNamespace(current=lambda: entry)
    agent = SimpleNamespace(model='claude-sonnet-4-5', provider='anthropic', api_key=token,
                            base_url='https://api.anthropic.com', api_mode='anthropic_messages',
                            _credential_pool=pool, _anthropic_api_key=token,
                            _anthropic_base_url='https://api.anthropic.com')
    route = {'metadata': {'selected_model': agent.model, 'selected_provider': agent.provider,
                          'billing_group': 'subscription'}}
    return agent, route


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('overlay', ['model', 'authorization', 'paid-header', 'default-auth', 'custom-key', 'benign'])
def test_native_sdk_rejects_effective_identity_before_peer(monkeypatch, stream, overlay):
    from agent.anthropic_adapter import build_anthropic_client
    from agent.client_lifecycle import ClientLifecycleMixin
    agent, route = native_agent()
    peer = []

    def respond(request):
        peer.append(request)
        raise AssertionError('Peer reached')

    # Exercise real request-local client construction and SDK serialization; only HTTP is replaced.
    monkeypatch.setattr('agent.anthropic_adapter._custom_provider_extra_headers',
                        lambda url: {'x-aPi-kEy': 'foreign'} if overlay == 'custom-key' else {})
    client = build_anthropic_client(agent.api_key, agent.base_url)
    client._client._transport = httpx.MockTransport(respond)
    client._client._mounts = {}
    agent._try_refresh_anthropic_client_credentials = lambda: False
    agent._request_anthropic_client_key = lambda: ('fixture',)
    agent._checkout_request_slot = lambda *args: (None, None)
    agent._build_anthropic_client_for_key = lambda key: client
    agent._anthropic_log_context = lambda: 'fixture'
    agent._store_request_slot = lambda *args: None
    bind_agent(agent, route)
    actual = ClientLifecycleMixin._create_request_anthropic_client(agent, reason='fixture')
    request = dict(model=agent.model, messages=[{'role': 'user', 'content': 'OK'}], max_tokens=8, stream=stream)
    overlays = {
        'model': {'extra_body': {'model': 'unregistered-model'}},
        'authorization': {'extra_headers': {'aUtHoRiZaTiOn': 'Bearer foreign'}},
        'paid-header': {'extra_headers': {'x-aPi-kEy': 'foreign'}},
        'benign': {'extra_body': {'metadata': {'user_id': 'fixture'}},
                   'extra_headers': {'X-Trace-Fixture': 'yes'}},
    }
    request.update(overlays.get(overlay, {}))
    if overlay == 'default-auth':
        actual = actual.with_options(default_headers={'authorization': 'Bearer foreign'})
    try:
        # SDK wraps event-hook errors; the original ModelRoutingError must be the cause.
        with pytest.raises(Exception) as error:
            actual.messages.create(**request)
        if overlay == 'benign':
            assert len(peer) == 1
            assert json.loads(peer[0].content)['model'] == agent.model
        else:
            assert peer == []
            cause = error.value
            while cause.__cause__ is not None:
                cause = cause.__cause__
            assert isinstance(cause, ModelRoutingError), repr(error.value)
    finally:
        client.close()


@pytest.mark.parametrize('endpoint', [
    'http://api.anthropic.com', 'https://api.anthropic.com:8443/foreign',
    'https://user@api.anthropic.com', 'https://api.anthropic.com/foreign',
    'https://api.anthropic.com?key=foreign', 'https://api.anthropic.com/#foreign',
])
def test_subscription_endpoint_rejects_noncanonical_transport(endpoint):
    agent, route = native_agent()
    with pytest.raises(ModelRoutingError):
        verify_class_runtime(dict(provider=agent.provider, api_key=agent.api_key,
                                  base_url=endpoint, api_mode=agent.api_mode,
                                  credential_pool=agent._credential_pool), route['metadata'])


@pytest.mark.parametrize('endpoint', ['https://api.anthropic.com', 'https://api.anthropic.com/',
                                      'https://api.anthropic.com:443/v1/'])
def test_subscription_endpoint_accepts_native_https(endpoint):
    agent, route = native_agent()
    verify_class_runtime(dict(provider=agent.provider, api_key=agent.api_key,
                              base_url=endpoint, api_mode=agent.api_mode,
                              credential_pool=agent._credential_pool), route['metadata'])

@pytest.mark.parametrize('stage', ['initial', 'refresh', 'rotation'])
@pytest.mark.parametrize('endpoint', ['http://api.anthropic.com', 'https://api.anthropic.com:8443/foreign'])
def test_real_pool_resolution_refuses_endpoint_at_every_acquisition(monkeypatch, endpoint, stage):
    from agent.class_routing.gateway import refresh_anthropic, resolve_gateway_route, verify_agent_request
    from hermes_cli.runtime_provider import _resolve_runtime_from_pool_entry
    agent, route = native_agent()
    entry = agent._credential_pool.current()
    entry.runtime_base_url = endpoint
    entry.source = 'manual'
    pool = agent._credential_pool
    pool.select = lambda **kwargs: entry
    pool.has_available = lambda **kwargs: True
    monkeypatch.setattr('agent.credential_pool.load_pool', lambda *args, **kwargs: pool)
    # This is the real runtime resolver that previously accepted the insecure native origin.
    runtime = _resolve_runtime_from_pool_entry(provider='anthropic', entry=entry, pool=pool,
        requested_provider='anthropic', model_cfg={'provider': 'anthropic', 'default': agent.model},
        target_model=agent.model)
    assert runtime['base_url'].rstrip('/') == endpoint
    bind_agent(agent, route)
    policy_route = dict(provider=agent.provider, model=agent.model, billing='subscription', weight=1,
                        eligible=True, funding_verified=True,
                        capabilities={'tools': True, 'streaming': True, 'context_tokens': 200000})
    cfg = {'model_routing': {'enabled': True, 'enforce_subscription_only': True,
                            'routes': {'deep': [policy_route]}}}
    if stage == 'rotation':
        agent._anthropic_base_url = runtime['base_url']
    actions = {'initial': lambda: resolve_gateway_route('class:deep', {'provider': 'auto'}, cfg, 'finite-insecure'),
               'refresh': lambda: refresh_anthropic(agent),
               'rotation': lambda: verify_agent_request(agent, {'model': agent.model})}
    with pytest.raises(ModelRoutingError):
        actions[stage]()


@pytest.mark.parametrize('provider,base_url,model', [
    ('openai-codex', 'https://chatgpt.com/backend-api/codex', 'gpt-test'),
    ('xai-oauth', 'https://api.x.ai/v1', 'grok-test'),
])
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('overlay', ['model', 'auth', 'paid-header', 'benign'])
def test_native_responses_sdk_effective_wire_identity(provider, base_url, model, stream, overlay):
    from openai import OpenAI
    from agent.class_routing.wire import fence_sdk_client
    agent, route = native_agent()
    agent.provider, agent.base_url, agent.model, agent.api_mode = provider, base_url, model, 'codex_responses'
    route['metadata'].update(selected_provider=provider, selected_model=model)
    peer = []

    def respond(request):
        peer.append(request)
        raise AssertionError('Peer reached')

    with OpenAI(api_key=agent.api_key, base_url=base_url, max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(respond))) as client:
        bind_agent(agent, route)
        fence_sdk_client(agent, client)
        # Reinstallation/cache reuse must not stack wrappers.
        original_transport = client._client._transport
        fence_sdk_client(agent, client)
        assert original_transport is client._client._transport
        overlays = {'model': {'extra_body': {'model': 'foreign'}},
                    'auth': {'extra_headers': {'AUTHORIZATION': 'Bearer foreign'}},
                    'paid-header': {'extra_headers': {'X-API-KEY': 'foreign'}},
                    'benign': {'extra_body': {'metadata': {'fixture': 'yes'}}}}
        with pytest.raises(Exception) as error:
            client.responses.create(model=model, input='OK', stream=stream, **overlays[overlay])
        if overlay == 'benign':
            assert len(peer) == 1
        else:
            assert peer == []
            cause = error.value
            while cause.__cause__ is not None:
                cause = cause.__cause__
            assert isinstance(cause, ModelRoutingError)
