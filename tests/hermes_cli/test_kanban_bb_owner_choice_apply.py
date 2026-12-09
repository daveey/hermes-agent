"""Synthetic ID-only composed proof-read -> canonical adapter -> public receipt."""
from tests._fixtures.kanban_sqlite import local_kanban_oracle
import copy
import importlib
import json
import sys

import pytest

from tests.hermes_cli import test_kanban_bb_owner_choice_verify as helpers

evidence = helpers.evidence
v = importlib.import_module('hermes_cli.kanban_bb_owner_choice.verify')
a = importlib.import_module('hermes_cli.kanban_bb_owner_choice.apply')
r = importlib.import_module('hermes_cli.kanban_bb_owner_choice_runtime')


@pytest.fixture
def canonical(evidence, monkeypatch):
    records, reads, _ = evidence
    args = records['hr-fixture-choice']['args']
    receipt = {k: val for k, val in args['binding'].items() if k not in ('version', 'choices')}
    receipt.update(version=1, provenance='recorded_bb_owner_choice', operation_id=args['operation_id'],
                   choice=copy.deepcopy(args['choice']), execution_started=False)
    requests, tokens = [], []

    def secret(key):
        assert reads == ['hr-fixture-choice', 'hr-fixture-binding', 'hr-fixture-proof'] * (len(requests) + 1)
        assert key == 'HERMES_CP_BB_OWNER_CHOICE_TOKEN'
        return 'synthetic-distinct-principal'

    class Client:
        def __init__(self, *, token):
            tokens.append(token)

        def request(self, method, path, *, body):
            requests.append((method, path, copy.deepcopy(body)))
            return {'receipt': copy.deepcopy(receipt)}

    monkeypatch.setattr(a, 'get_secret_str', secret)
    monkeypatch.setattr(a, 'ControlPlaneClient', Client)
    return records, reads, receipt, requests, tokens


def run():
    return a.apply('hr-fixture-choice', 'hr-fixture-proof')


def test_exact_public_receipt_payload_and_no_private_authority(canonical):
    records, reads, receipt, requests, tokens = canonical
    assert run() == receipt
    assert reads == ['hr-fixture-choice', 'hr-fixture-binding', 'hr-fixture-proof']
    assert tokens == ['synthetic-distinct-principal']
    assert requests == [('POST', '/v1/private/bb-owner-choice/record', dict(task='t_synthetic',
        args=records['hr-fixture-choice']['args'], choice_request_id='hr-fixture-choice',
        proof_request_id='hr-fixture-proof'))]
    assert 'actor' not in json.dumps(requests) and 'scope' not in json.dumps(requests)
    assert 'node' not in json.dumps(run())


def test_repeat_live_ids_reverify_and_keep_same_effect_identity(canonical):
    _, _, receipt, requests, _ = canonical
    assert run() == run() == receipt
    assert len(requests) == 2 and requests[0] == requests[1]


@pytest.mark.parametrize('value', [None, '', ' ', 1, False, {}, []])
def test_missing_or_invalid_distinct_principal_never_uses_global(canonical, monkeypatch, value):
    monkeypatch.setattr(a, 'get_secret_str', lambda key: value)
    with pytest.raises(Exception) as caught:
        run()
    assert type(caught.value) is OSError
    assert canonical[3:] == ([], [])


@pytest.mark.parametrize('state', ['done', 'failed', 'expired', 'quarantined', 'queued'])
def test_terminal_original_no_fresh_effect(canonical, state):
    canonical[0]['hr-fixture-choice']['state'] = state
    with pytest.raises(OSError):
        run()
    assert canonical[3:] == ([], [])


@pytest.mark.parametrize('which,path,value', [
    ('choice', 'from', 'gw:foreign'), ('proof', 'to_gw', 'foreign'),
    ('proof', 'result.recorded', False), ('proof', 'result.actor.node', ''),
    ('binding', 'result.tenant', 'hermes'), ('choice', 'args.binding.generation', 'f' * 64),
    ('choice', 'args.choice.value', 'option-b'), ('choice', 'base_version', 0),
])
def test_independent_proof_failure_precedes_secret_or_cp(canonical, which, path, value):
    helpers.edit(canonical[0]['hr-fixture-' + which], path, value)
    with pytest.raises(OSError):
        run()
    assert canonical[3:] == ([], [])


@pytest.mark.parametrize('field', [
    'version', 'provenance', 'operation_id', 'owner_gateway', 'owner_profile', 'board',
    'task', 'tenant', 'generation', 'choice', 'execution_started',
])
@pytest.mark.parametrize('value', [None, True, 1.0, [], {}, 'foreign'])
def test_every_receipt_field_is_exact_not_truthy(canonical, field, value):
    receipt = canonical[2]
    if field == 'choice' and value == {}:
        value = dict(label='Use synthetic option A', value='option-b')
    receipt[field] = value
    with pytest.raises(OSError):
        run()
    assert len(canonical[3]) == 1


@pytest.mark.parametrize('field', ['version', 'provenance', 'operation_id', 'owner_gateway',
    'owner_profile', 'board', 'task', 'tenant', 'generation', 'choice', 'execution_started'])
def test_missing_receipt_field(canonical, field):
    canonical[2].pop(field)
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('extra', ['actor', 'recorded', 'state', 'scope', 'choice_request_id'])
def test_private_or_unfrozen_receipt_extensions_refuse(canonical, extra):
    canonical[2][extra] = 'invented'
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('result', [None, {}, [], {'receipt': None}, {'receipt': False},
                                    {'receipt': {}, 'extra': True}, ['receipt']])
def test_private_wrapper_no_coercion(canonical, monkeypatch, result):
    class Client:
        def __init__(self, **kwargs):
            pass

        def request(self, *args, **kwargs):
            return result

    monkeypatch.setattr(a, 'ControlPlaneClient', Client)
    with pytest.raises(OSError):
        run()


def test_commit_before_reply_unknown_no_implicit_replay(canonical, monkeypatch, capsys):
    committed = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def request(self, method, path, *, body):
            committed.append(body)
            raise TimeoutError('synthetic private node/person/token must not escape')

    monkeypatch.setattr(a, 'ControlPlaneClient', Client)
    assert r.main(['owner', 'hr-fixture-choice', 'hr-fixture-proof']) == 3
    assert json.loads(capsys.readouterr().out) == dict(ok=False, retryable=True, error='unavailable')
    assert len(committed) == 1


def test_default_argv_success(canonical, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['private-cli', 'owner', 'hr-fixture-choice', 'hr-fixture-proof'])
    assert r.main() == 0
    assert json.loads(capsys.readouterr().out) == dict(ok=True, result=canonical[2])


@pytest.mark.parametrize('argv', [[], ['owner'], ['owner', 'x'], ['owner', 'x', 'y', '{}'],
                                  ['receipt', 'x'], ['apply', 'x', 'y'], ['--db', '/path', '{}']])
def test_usage_does_not_touch_records_or_cp(canonical, argv, capsys):
    assert r.main(argv) == 64
    assert json.loads(capsys.readouterr().out) == dict(ok=False, error='usage')
    assert not canonical[1] and not canonical[3] and not canonical[4]


def test_detached_return_does_not_alias_response(canonical):
    result = run()
    result['choice']['value'] = 'mutated'
    assert canonical[2]['choice']['value'] == 'option-a'


def test_wrapper_extension_refuses_otherwise_exact_receipt(canonical):
    args = canonical[0]['hr-fixture-choice']['args']
    with pytest.raises(OSError):
        a.checked_receipt(dict(receipt=canonical[2], extra=True), args)


def test_profile_scoped_secret_has_no_publisher_fallback(canonical, monkeypatch):
    from agent import secret_scope

    monkeypatch.setattr(a, 'get_secret_str', secret_scope.get_secret_str)
    bound = secret_scope.set_secret_scope({'HERMES_CP_CARD_PUBLISHER_TOKEN': 'not-authority'})
    try:
        with pytest.raises(OSError):
            run()
        assert not canonical[3] and not canonical[4]
    finally:
        secret_scope.reset_secret_scope(bound)


def test_registered_secret_is_hidden_and_password():
    from hermes_cli.config import OPTIONAL_ENV_VARS

    entry = OPTIONAL_ENV_VARS['HERMES_CP_BB_OWNER_CHOICE_TOKEN']
    assert entry['password'] is True and entry['advanced'] is True
