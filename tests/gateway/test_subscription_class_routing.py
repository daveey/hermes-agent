"""Finite gateway class markers must never be sent literally to a paid provider."""
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def config():
    def route(provider, model):
        return dict(provider=provider, model=model, billing='subscription', weight=1,
                    eligible=True, funding_verified=True,
                    capabilities={'tools': True, 'streaming': True, 'context_tokens': 200000})
    return {'model': {'default': 'class:deep', 'provider': 'auto'},
            'model_routing': {'enabled': True, 'enforce_subscription_only': True,
                              'routes': {'deep': [route('anthropic', 'claude-test'),
                                                  route('openai-codex', 'gpt-test')]}},
            'fallback_providers': [{'model': 'paid', 'provider': 'openrouter'}]}


@pytest.fixture
def native_pools(monkeypatch):
    from agent import credential_pool
    from hermes_cli import runtime_provider
    pools = {}
    for provider, key in [('anthropic', 'sk-ant-' + 'oat-test'), ('openai-codex', 'test-oauth')]:
        entry = SimpleNamespace(auth_type='oauth', access_token=key, runtime_api_key=key)
        pools[provider] = SimpleNamespace(has_available=Mock(return_value=True),
                                          select=Mock(return_value=entry), current=lambda e=entry: e)
    def load(provider, *, allowed_auth_types):
        assert allowed_auth_types == {'oauth'}
        return pools[provider]
    monkeypatch.setattr(credential_pool, 'load_pool', load)
    monkeypatch.setattr(runtime_provider, '_pool_entry_api_key', lambda entry: entry.runtime_api_key)
    def resolve(*, provider, entry, model_cfg, pool, requested_provider, target_model):
        assert not target_model.startswith('class:')
        return dict(provider=provider, requested_provider=provider, api_key=entry.runtime_api_key,
                    base_url=('https://api.anthropic.com' if provider == 'anthropic'
                              else 'https://chatgpt.com/backend-api/codex'),
                    api_mode='anthropic_messages' if provider == 'anthropic' else 'codex_responses',
                    credential_pool=pool)
    monkeypatch.setattr(runtime_provider, '_resolve_runtime_from_pool_entry', resolve)
    monkeypatch.setattr(runtime_provider, '_raise_if_provider_disabled', lambda provider: None)
    return pools


def test_policy_resolution_defers_literal_class_before_auto_paid_resolver(tmp_path, monkeypatch):
    from gateway.run_turn_prepare import _resolve_policy_agent_runtime
    from gateway import session_authorities, session_policy, session_worker_construct
    from hermes_cli import runtime_provider, runtime_provider_custom
    cfg = config()
    policy = SimpleNamespace(effective=lambda authority: (cfg, 'class:deep'), request_json='{}')
    monkeypatch.setattr(session_authorities, 'active_authority', lambda runner: None)
    monkeypatch.setattr(session_policy, 'route_launch_key', lambda *a: None)
    sent = []
    def old_paid(**kwargs):
        sent.append(('openrouter', kwargs['target_model']))
        return {'provider': 'openrouter', 'api_key': 'test-paid'}
    monkeypatch.setattr(runtime_provider_custom, '_resolve_named_custom_runtime', lambda **kw: None)
    monkeypatch.setattr(runtime_provider, 'resolve_runtime_with_fallback',
                        lambda *a, **kw: (old_paid(**kw), None))
    model, runtime = _resolve_policy_agent_runtime(SimpleNamespace(), policy)
    assert sent == []  # On the old core: [('openrouter', 'class:deep')].
    assert model == 'class:deep' and runtime['provider'] == 'auto'


@pytest.mark.parametrize('form', ['chat', 'z'])
@pytest.mark.parametrize('provider', [None, 'auto'])
@pytest.mark.parametrize('held', ['anthropic', 'openrouter', 'custom'])
def test_class_launch_does_not_inherit_concrete_provider(tmp_path, monkeypatch, native_pools, form, provider, held):
    from hermes_cli._parser import build_top_level_parser
    from hermes_cli.gateway_chat import _requested_policy
    from gateway.session_policy import build_policy
    from gateway.session_worker_construct import route_runtime
    from agent.class_routing.gateway import resolve_gateway_route
    import agent.class_routing.runtime as class_runtime

    argv = (['chat', '-Q', '--oneshot', '-q', 'probe'] if form == 'chat' else ['-z', 'probe'])
    argv += ['-m', 'class:deep'] + (['--provider', provider] if provider else [])
    parser, _, _ = build_top_level_parser()
    params = dict(_requested_policy(parser.parse_args(argv)), cwd=str(tmp_path))
    cfg = config()
    cfg['model'] = {'default': 'old-model', 'provider': held, 'base_url': 'https://old.invalid/v1',
                    'api_mode': 'chat_completions', 'key_env': 'OLD_KEY', 'context_length': 999999}
    before = deepcopy(cfg)
    policy = build_policy(params, cfg, profile_terminal=False)
    frozen = policy.config()
    assert frozen['model']['provider'] == 'auto'
    assert not {'base_url', 'api_mode', 'key_env', 'context_length'} & frozen['model'].keys()
    runtime, fallback = route_runtime(policy, frozen, policy.model, None)
    assert runtime == {'provider': 'auto', 'requested_provider': 'auto'} and fallback is None
    seen = []
    original = class_runtime.resolve_model_route
    def record(model, provider, **kwargs):
        seen.append((model, provider))
        return original(model, provider, **kwargs)
    monkeypatch.setattr(class_runtime, 'resolve_model_route', record)
    model, resolved = resolve_gateway_route(policy.model, runtime, frozen, f'launch-{form}-{provider}-{held}')
    assert seen == [('class:deep', 'auto')]
    assert resolved['_class_route']['metadata']['billing_group'] == 'subscription'
    assert model in {'claude-test', 'gpt-test'}
    assert cfg == before
    assert json.loads(policy.request_json).get('provider') == provider


@pytest.mark.parametrize('provider', ['anthropic', 'openrouter', 'class:deep/provider:auto'])
def test_class_launch_explicit_concrete_provider_still_refused(tmp_path, native_pools, provider):
    from gateway.session_policy import build_policy
    from gateway.session_worker_construct import route_runtime
    from agent.class_routing.gateway import resolve_gateway_route
    from agent.class_routing.policy import ModelRoutingError
    policy = build_policy(dict(cwd=str(tmp_path), model='class:deep', provider=provider),
                          config(), profile_terminal=False)
    runtime, _ = route_runtime(policy, policy.config(), policy.model, None)
    assert runtime['requested_provider'] == provider
    with pytest.raises(ModelRoutingError, match='Unknown class or non-auto class provider'):
        resolve_gateway_route(policy.model, runtime, policy.config(), 'explicit-refused')
    assert all(not pool.select.called for pool in native_pools.values())


def test_fresh_sessions_balance_native_subscription_before_send(tmp_path, monkeypatch, native_pools):
    from agent.class_routing.gateway import resolve_gateway_route, bind_agent, verify_agent_request
    cfg = config()
    before = deepcopy(cfg)
    providers = []
    for i in range(4):
        model, runtime = resolve_gateway_route('class:deep', {'provider': 'auto'}, cfg, f'finite-{i}')
        route = runtime.pop('_class_route')
        agent = SimpleNamespace(model=model, **runtime, _credential_pool=runtime['credential_pool'],
                                _fallback_chain=[{'provider': 'openrouter'}])
        bind_agent(agent, route)
        verify_agent_request(agent, {'model': model})
        assert not model.startswith('class:') and agent._fallback_chain == []
        providers.append(runtime['provider'])
        again, same = resolve_gateway_route('class:deep', {'provider': 'auto'}, cfg, f'finite-{i}')
        assert (again, same['provider']) == (model, runtime['provider'])
    assert providers == ['anthropic', 'openai-codex', 'anthropic', 'openai-codex']
    assert cfg == before


@pytest.mark.parametrize('control', ['disabled', 'ineligible', 'exhausted', 'paid', 'wrong-provider', 'no-id'])
def test_class_controls_fail_closed(control, native_pools):
    from agent.class_routing.gateway import resolve_gateway_route
    from agent.class_routing.policy import ModelRoutingError
    cfg = config()
    runtime, sid = {'provider': 'auto'}, 'finite-control'
    def disable():
        cfg['model_routing']['enabled'] = False
    def ineligible():
        for route in cfg['model_routing']['routes']['deep']:
            route['eligible'] = False
    def exhausted():
        for pool in native_pools.values():
            pool.has_available.return_value = False
    def paid():
        cfg['model_routing']['allow_metered'] = True
        cfg['model_routing']['routes']['deep'] = [dict(provider='openrouter', model='paid', billing='metered',
            weight=1, eligible=True, funding_verified=True, capabilities={'tools': True, 'streaming': True})]
    actions = {'disabled': disable, 'ineligible': ineligible, 'exhausted': exhausted, 'paid': paid,
               'wrong-provider': lambda: runtime.update(provider='openrouter'), 'no-id': lambda: None}
    actions[control]()
    sid = '' if control == 'no-id' else sid
    with pytest.raises(ModelRoutingError):
        resolve_gateway_route('class:deep', runtime, cfg, sid)
    assert all(not pool.select.called for pool in native_pools.values())


@pytest.mark.parametrize('change', ['paid-key', 'paid-provider', 'changed-model', 'paid-endpoint'])
def test_presend_fence_rejects_escaped_subscription(change, native_pools):
    from agent.class_routing.gateway import resolve_gateway_route, bind_agent, verify_agent_request
    from agent.class_routing.policy import ModelRoutingError
    model, runtime = resolve_gateway_route('class:deep', {'provider': 'auto'}, config(), 'finite-fence')
    route = runtime.pop('_class_route')
    agent = SimpleNamespace(model=model, **runtime, _credential_pool=runtime['credential_pool'])
    bind_agent(agent, route)
    request = {'model': model}
    if change == 'paid-key':
        agent.api_key = 'sk-paid-test'
    elif change == 'paid-provider':
        agent.provider = 'openrouter'
    elif change == 'changed-model':
        request['model'] = 'paid-model'
    else:
        agent.base_url = 'https://openrouter.ai/api/v1'
    with pytest.raises(ModelRoutingError):
        verify_agent_request(agent, request)


def test_managed_concrete_paid_pin_refused(native_pools):
    from agent.class_routing.gateway import resolve_gateway_route
    from agent.class_routing.policy import ModelRoutingError
    with pytest.raises(ModelRoutingError):
        resolve_gateway_route('paid', {'provider': 'openrouter'}, config(), 'finite-pin')
    assert all(not pool.select.called for pool in native_pools.values())


def test_usage_receipt_preserves_terminal_identity_and_unknown_served_model(tmp_path):
    from hermes_cli.oneshot import _write_usage_file
    from agent.served_model import result_model_fields
    result = {'completed': True, 'model': 'gpt-test', 'provider': 'openai-codex', 'session_id': 'local-finite',
              **result_model_fields(SimpleNamespace(model='gpt-test'))}
    path = tmp_path / 'usage.json'
    _write_usage_file(str(path), result)
    receipt = json.loads(path.read_text())
    assert receipt['completed'] is True and receipt['failed'] is False
    assert receipt['session_id'] == result['session_id']
    assert (receipt['model'], receipt['provider']) == ('gpt-test', 'openai-codex')
    assert 'served_model' in receipt and receipt['served_model'] is None

def test_oauth_only_pool_cannot_select_or_rotate_to_paid_key(monkeypatch):
    from agent.credential_pool import CredentialPool, PooledCredential
    entries = [PooledCredential(id='paid', provider='anthropic', auth_type='api_key',
                               access_token='sk-ant-paid', source='manual', label='paid', priority=0),
               PooledCredential(id='oauth', provider='anthropic', auth_type='oauth',
                               access_token='sk-ant-oat-fixture', source='manual', label='oauth', priority=1)]
    pool = CredentialPool('anthropic', entries, allowed_auth_types={'oauth'})
    monkeypatch.setattr(pool, '_persist', lambda **kwargs: None)
    monkeypatch.setattr(pool, '_resync_stale_entry', lambda entry: entry)
    monkeypatch.setattr(pool, '_entry_needs_refresh', lambda entry: False)
    assert pool.select(model='claude-test').id == 'oauth'
    assert {entry.id for entry in pool.entries()} == {'paid', 'oauth'}
    next(entry for entry in pool.entries() if entry.id == 'oauth').last_status = 'dead'
    assert pool.select(model='claude-test') is None
    assert {entry.id for entry in pool.entries()} == {'paid', 'oauth'}


def test_unresolved_class_cannot_reach_any_provider_send():
    from agent.class_routing.gateway import verify_agent_request
    from agent.class_routing.policy import ModelRoutingError
    with pytest.raises(ModelRoutingError):
        verify_agent_request(SimpleNamespace(model='class:deep'), {'model': 'class:deep'})


def test_reused_cached_gateway_agent_adopts_rotated_pool_token_on_bind(monkeypatch):
    """Turn 2 on a cached gateway agent must adopt a rotated OAuth token from Turn 2's freshly
    loaded route pool instead of failing verify_agent_request with stale Turn 1 credentials."""
    from agent.credential_pool import CredentialPool, PooledCredential
    from agent.class_routing.gateway import bind_agent, verify_agent_request

    base_url = 'https://chatgpt.com/backend-api/codex'
    e1_t1 = PooledCredential(
        id='c1', provider='openai-codex', auth_type='oauth',
        access_token='tok-t1', refresh_token='ref-t1', source='manual', label='c1', priority=0,
    )
    pool_t1 = CredentialPool('openai-codex', [e1_t1], allowed_auth_types={'oauth'})
    monkeypatch.setattr(pool_t1, '_persist', lambda **kwargs: None)
    monkeypatch.setattr(pool_t1, '_resync_stale_entry', lambda entry: entry)
    monkeypatch.setattr(pool_t1, '_entry_needs_refresh', lambda entry: False)
    pool_t1.select(model='gpt-test')

    def _swap(entry):
        agent.api_key = entry.runtime_api_key
        agent._credential_pool_entry_id = entry.id
        return True

    agent = SimpleNamespace(
        model='gpt-test', provider='openai-codex', api_key='tok-t1',
        base_url=base_url, api_mode='codex_responses',
        _credential_pool=pool_t1, _credential_pool_entry_id='c1',
        _swap_credential=_swap,
    )
    meta = {'selected_model': 'gpt-test', 'selected_provider': 'openai-codex', 'billing_group': 'subscription'}
    bind_agent(agent, {'metadata': meta, 'config': {}, 'pool': pool_t1, 'entry_id': 'c1'})
    assert agent._subscription_bound_key == 'tok-t1'

    # Between Turn 1 and Turn 2, another process rotated c1 -> tok-t2 on disk, and Turn 2's
    # resolve_gateway_route selected c2 from a freshly loaded pool_t2.
    e1_t2 = PooledCredential(
        id='c1', provider='openai-codex', auth_type='oauth',
        access_token='tok-t2', refresh_token='ref-t2', source='manual', label='c1', priority=0,
    )
    e2_t2 = PooledCredential(
        id='c2', provider='openai-codex', auth_type='oauth',
        access_token='tok-c2', refresh_token='ref-c2', source='manual', label='c2', priority=1,
    )
    pool_t2 = CredentialPool('openai-codex', [e1_t2, e2_t2], allowed_auth_types={'oauth'})
    pool_t2._current_id = 'c2'

    bind_agent(agent, {'metadata': meta, 'config': {}, 'pool': pool_t2, 'entry_id': 'c2'})
    assert agent.api_key == 'tok-t2'
    assert agent._credential_pool is pool_t2
    verify_agent_request(agent, {'model': 'gpt-test'})



from tests._fixtures import routing_state as routing_oracle

@pytest.fixture(autouse=True)
def _local_routing_oracle(monkeypatch):
    from agent.class_routing import selection, state
    monkeypatch.setattr(selection, "RoutingState", routing_oracle.RoutingState)
    monkeypatch.setattr(state, "RoutingState", routing_oracle.RoutingState)
