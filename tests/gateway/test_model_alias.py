"""Model alias behavior contracts."""

import pytest
from persistence_assembly import open_persistence, profile_scope
from dataclasses import asdict
from types import SimpleNamespace
from pathlib import Path


# ``/model <alias>`` keeps the alias endpoint's own credential on the next turn.
@pytest.mark.asyncio
async def test_model_switch_to_a_keyed_direct_alias_runs_the_next_turn_with_its_own_key(tmp_path, monkeypatch):
    """A direct alias declares its endpoint's credential (``key_env`` or a literal ``api_key``). The
    route change drops the old endpoint's credentials; the alias's own must take their place in the
    committed selection, or the next turn sends ``no-key-required`` to the alias host."""
    from dataclasses import asdict
    from types import SimpleNamespace
    from gateway.run_turn_prepare import _resolve_policy_agent_runtime
    from gateway.session_mutation_model import prepare_model
    from gateway.session_policy import bind_launch_key, build_policy, restore_policy
    from hermes_cli import model_switch
    old_url, far_url = 'http://127.0.0.1:9/v1', 'http://127.0.0.3:9/v1'
    monkeypatch.setenv('FAR_ALIAS_KEY', 'sk-far-env')
    monkeypatch.setitem(model_switch.DIRECT_ALIASES, 'far-env', model_switch.DirectAlias(
        'far-model', 'custom', far_url, key_env='FAR_ALIAS_KEY'))
    monkeypatch.setitem(model_switch.DIRECT_ALIASES, 'far-literal', model_switch.DirectAlias(
        'far-model', 'custom', far_url, api_key='sk-far-literal'))
    monkeypatch.setitem(model_switch.DIRECT_ALIASES, 'far-ref', model_switch.DirectAlias(
        'far-model', 'custom', far_url, api_key='${FAR_ALIAS_KEY}'))
    # The owner reads the alias credential from its own profile's config.yaml (N48).
    (tmp_path / 'config.yaml').write_text(
        'model_aliases:\n'
        f'  far-env: {{model: far-model, provider: custom, base_url: "{far_url}", key_env: FAR_ALIAS_KEY}}\n'
        f'  far-literal: {{model: far-model, provider: custom, base_url: "{far_url}", api_key: sk-far-literal}}\n'
        f'  far-ref: {{model: far-model, provider: custom, base_url: "{far_url}", api_key: "${{FAR_ALIAS_KEY}}"}}\n')
    with open_persistence(profile_scope(home=tmp_path)) as handle:
        authority = SimpleNamespace(instance_id='i', epoch=1, profile_id='p', persistence=handle)
        runner = SimpleNamespace(session_authority=authority,
                                 _resolve_session_agent_runtime=lambda **k: (None, {'api_key': 'sk-endpoint-a'}))
        authority.runner = runner
        config = {'model': {'provider': 'custom', 'default': 'a', 'base_url': old_url, 'key_env': 'ENDPOINT_A_KEY'}}
        private = {}
        policy = build_policy({'cwd': str(tmp_path), 'model': 'a', 'provider': 'custom', 'base_url': old_url,
                               'api_key': 'sk-endpoint-a'}, config, private_secrets=private)
        policy = bind_launch_key(authority, 'sid', policy, 'sk-endpoint-a', config_secrets=private)
        prepared = {'snapshot': {'receipt': {'session_id': 'sid', 'policy': asdict(policy)}}}
        # Every credential shape a direct alias can declare (DirectAlias / direct_alias_api_key).
        for alias, expected in (('far-env', 'sk-far-env'), ('far-literal', 'sk-far-literal'),
                                ('far-ref', 'sk-far-env')):
            monkeypatch.setattr(model_switch, 'switch_model', lambda alias=alias, **k: model_switch.ModelSwitchResult(
                success=True, new_model='far-model', target_provider='custom', base_url=far_url,
                api_key='resolved-at-switch', resolved_via_alias=alias))
            switched = restore_policy((await prepare_model(authority, SimpleNamespace(source=None, route='r'),
                                                           {'model': alias}, prepared))['policy'])
            assert switched.credential_ref is None, "endpoint A's launch key crossed to the alias host"
            assert 'sk-far-literal' not in switched.config_json, 'a literal alias key must stay private'
            runtime = _resolve_policy_agent_runtime(runner, switched)[1]
            assert runtime['base_url'].rstrip('/') == far_url
            assert runtime['api_key'] == expected, f'{alias}: the next turn ran without the alias key'


# N48/N30/E02: ``/model <alias>`` with a LITERAL alias key commits a reference to the alias entry,
# so a restarted owner re-derives it (no ``launch_credentials_unavailable`` wedge), and the key is
# read from this owner's profile, never from the process-global alias cache another served profile
# may have refilled.
@pytest.mark.asyncio
async def test_literal_alias_key_survives_owner_restart_and_stays_in_profile(tmp_path, monkeypatch):
    from gateway.run_turn_prepare import _resolve_policy_agent_runtime
    from gateway.session_mutation_model import prepare_model
    from gateway.session_policy import build_policy, restore_policy
    from hermes_cli import model_switch
    old_url, far_url = 'http://127.0.0.1:9/v1', 'http://127.0.0.3:9/v1'
    (tmp_path / 'config.yaml').write_text(
        f'model_aliases:\n  Far: {{model: far-model, provider: custom, base_url: "{far_url}", api_key: sk-far-literal}}\n')
    # What another served profile's own /model left in the process-global cache.
    monkeypatch.setitem(model_switch.DIRECT_ALIASES, 'far', model_switch.DirectAlias(
        'far-model', 'custom', far_url, api_key='sk-other-profile'))

    def owner():
        authority = SimpleNamespace(instance_id='i', epoch=1, profile_id='p', persistence=handle)
        authority.runner = SimpleNamespace(session_authority=authority,
                                           _resolve_session_agent_runtime=lambda **k: (None, {}))
        return authority

    def switch(alias, base_url):
        monkeypatch.setattr(model_switch, 'switch_model', lambda **k: model_switch.ModelSwitchResult(
            success=True, new_model=alias + '-model', target_provider='custom', base_url=base_url,
            api_key='resolved-at-switch', resolved_via_alias=alias))

    with open_persistence(profile_scope(home=tmp_path)) as handle:
        first = owner()
        policy = build_policy({'cwd': str(tmp_path), 'model': 'a', 'provider': 'custom', 'base_url': old_url},
                              {'model': {'provider': 'custom', 'default': 'a', 'base_url': old_url}})
        prepared = {'snapshot': {'receipt': {'session_id': 'sid', 'policy': asdict(policy)}}}
        switch('far', far_url)
        committed = (await prepare_model(first, SimpleNamespace(source=None, route='r'), {'model': 'far'},
                                         prepared))['policy']
        assert 'sk-far-literal' not in str(committed) and 'sk-other-profile' not in str(committed)
        switched = restore_policy(committed)
        assert _resolve_policy_agent_runtime(first.runner, switched)[1]['api_key'] == 'sk-far-literal'
        # Owner restart: a fresh authority over the same durable receipt, nothing in memory.
        restarted = owner()
        assert _resolve_policy_agent_runtime(restarted.runner, switched)[1]['api_key'] == 'sk-far-literal'
        switch('back', old_url)
        again = await prepare_model(restarted, SimpleNamespace(source=None, route='r'), {'model': 'back'},
                                    {'snapshot': {'receipt': {'session_id': 'sid', 'policy': committed}}})
        back = restore_policy(again['policy'])
        assert back.base_url == old_url and 'api_key_from' not in back.config()['model']


# A scalar ``model: <name>`` config is valid; the alias credential reader must not crash on it (N105).
def test_alias_credential_reader_accepts_a_scalar_model_entry(tmp_path):
    from gateway.session_mutation_model import _alias_credential
    from hermes_cli.model_switch import ModelSwitchResult

    (tmp_path / 'config.yaml').write_text('model: far-model\nmodel_aliases: {}\n')
    from persistence_assembly import profile_scope
    authority = SimpleNamespace(db=SimpleNamespace(db_path=str(Path(tmp_path) / 'state.db')),
                                persistence=SimpleNamespace(scope=profile_scope(home=tmp_path)))
    # A built-in direct alias the profile does not redeclare: both config sections are scanned.
    result = ModelSwitchResult(success=True, new_model='far-model', target_provider='custom',
                               base_url='http://127.0.0.3:9/v1', resolved_via_alias='far')
    assert _alias_credential(authority, result) == (None, None, None)
