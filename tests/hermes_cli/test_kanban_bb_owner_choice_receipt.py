"""Synthetic read-only recovery: exact authenticated query -> persisted receipt only."""
from tests._fixtures.kanban_sqlite import local_kanban_oracle
import copy
import importlib
import json
import sys

import pytest

from tests.hermes_cli import test_kanban_bb_owner_choice_verify as helpers

c = importlib.import_module('hermes_cli.kanban_bb_owner_choice.receipt')
r = importlib.import_module('hermes_cli.kanban_bb_owner_choice_runtime')
QUERY = 'bb-owner-receipt-147dfb9b-518d-4a2e-aaf1-b574ec6334b5'


@pytest.fixture
def recovery(monkeypatch):
    from pathlib import Path

    frozen = json.loads((Path(__file__).parent / 'fixtures/bb-owner-internal-v1.json').read_text())
    query = copy.deepcopy(frozen['receipt_query'])
    query['args']['binding']['choices'].append(dict(label='Use synthetic option B', value='option-b'))
    query.update(state='waiting', claims=1, created_at=0, done_at=None, result=None)
    result = {'receipt': copy.deepcopy(frozen['canonical_receipt'])}
    reads, requests, tokens = [], [], []

    class Source:
        gateway = 'fixture-owner'

        def read(self, identity):
            reads.append(identity)
            assert identity == QUERY
            return query

    class Client:
        def __init__(self, *, token):
            tokens.append(token)

        def request(self, method, path, *, body):
            requests.append((method, path, copy.deepcopy(body)))
            return result

    monkeypatch.setattr(c, 'configured_source', lambda: frozen['configured_source'])
    monkeypatch.setattr(c, 'Records', Source)
    monkeypatch.setattr(c, 'get_active_profile_name', lambda: 'default')
    monkeypatch.setattr(c, 'get_secret_str', lambda key: 'synthetic-principal'
                        if key == 'HERMES_CP_BB_OWNER_CHOICE_TOKEN' else None)
    monkeypatch.setattr(c, 'ControlPlaneClient', Client)
    return query, result, reads, requests, tokens, Source


def run():
    return c.receipt(QUERY)


def test_exact_readonly_payload_no_effect_or_original_replay(recovery, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('recovery cannot apply an input')

    monkeypatch.setattr(r, 'apply', forbidden)
    query, result, reads, requests, tokens, _ = recovery
    assert run() == result['receipt']
    assert reads == [QUERY]
    assert tokens == ['synthetic-principal']
    assert requests == [('POST', '/v1/private/bb-owner-choice/receipt',
                         dict(task='t_synthetic', args=query['args']))]
    # No mutable caller result aliases or private actor/IDs/authority on wire.
    out = run()
    out['choice']['value'] = 'mutated'
    assert result['receipt']['choice']['value'] == 'option-a'
    assert 'actor' not in json.dumps(requests) and 'scope' not in json.dumps(requests)


@pytest.mark.parametrize('value', [None, False, {}, [], 'not-receipt'])
def test_absent_or_malformed_receipt_unknown_never_apply(recovery, value, capsys):
    recovery[1]['receipt'] = value
    assert r.main(['receipt', QUERY]) == 3
    assert json.loads(capsys.readouterr().out) == dict(ok=False, retryable=True, error='unavailable')
    assert len(recovery[3]) == 1


@pytest.mark.parametrize('field', ['version', 'provenance', 'operation_id', 'owner_gateway',
    'owner_profile', 'board', 'task', 'tenant', 'generation', 'choice', 'execution_started'])
@pytest.mark.parametrize('value', [None, True, 1.0, {}, [], 'foreign'])
def test_every_public_receipt_field_exact(recovery, field, value):
    recovery[1]['receipt'][field] = value
    with pytest.raises(OSError):
        run()
    assert len(recovery[3]) == 1


@pytest.mark.parametrize('field', ['version', 'provenance', 'operation_id', 'owner_gateway',
    'owner_profile', 'board', 'task', 'tenant', 'generation', 'choice', 'execution_started'])
def test_missing_public_receipt_field(recovery, field):
    recovery[1]['receipt'].pop(field)
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('which', ['wrapper', 'receipt'])
def test_otherwise_exact_receipt_extensions_refuse(recovery, which):
    target = recovery[1] if which == 'wrapper' else recovery[1]['receipt']
    target['extra'] = 'not frozen'
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('path,value', helpers.ENVELOPE + [
    ('state', 'done'), ('state', 'queued'), ('state', 'quarantined'), ('state', 'failed'),
    ('state', 'expired'), ('state', {}), ('done_at', 1), ('done_at', False),
])
def test_query_envelope_and_live_service_custody(recovery, path, value):
    helpers.edit(recovery[0], path, value)
    with pytest.raises((OSError, ValueError, KeyError, TypeError)):
        run()
    assert not recovery[3] and not recovery[4]


BAD_ARGS = [(path, value) for path, value in helpers.BAD_ARGS
            if (path, value) not in [('binding_request_id', 'hr-fixture-choice'),
                                      ('binding_request_id', 'hr-fixture-proof')]]


@pytest.mark.parametrize('path,value', BAD_ARGS + [
    ('binding_request_id', QUERY), ('binding_request_id', None),
    ('operation_id', '247dfb9b-518d-4a2e-aaf1-b574ec6334b5'),
    ('binding.board', 'invalid/board'), ('binding.task', True),
    ('choice', dict(label='Use synthetic option A', value='option-a', authority=True)),
    ('binding.choices.0.label', ' ' * 61 + 'A'),
    ('binding.choices.0.value', ' ' * 121 + 'A'),
])
def test_exact_frozen_args_before_cp(recovery, path, value):
    helpers.edit(recovery[0]['args'], path, value)
    with pytest.raises((OSError, ValueError, KeyError, TypeError)):
        run()
    assert not recovery[3] and not recovery[4]


@pytest.mark.parametrize('path', ['', 'args', 'args.binding', 'args.choice'])
@pytest.mark.parametrize('mode', ['extra', 'missing'])
def test_query_shapes_exact(recovery, path, mode):
    target = recovery[0]
    for key in path.split('.') if path else []:
        target = target[key]
    if mode == 'extra':
        target['sending_profile'] = 'not-authenticated'
    else:
        target.pop(next(iter(target)))
    with pytest.raises((OSError, ValueError, KeyError, TypeError)):
        run()
    assert not recovery[3]


@pytest.mark.parametrize('profile,gateway', [('custom', 'fixture-owner'), ('', 'fixture-owner'),
    ('default', ''), ('other', 'fixture-owner'), ('default', 'foreign')])
def test_receiving_primary_route_not_replica(recovery, monkeypatch, profile, gateway):
    monkeypatch.setattr(c, 'get_active_profile_name', lambda: profile)
    recovery[5].gateway = gateway
    with pytest.raises(OSError):
        run()
    assert not recovery[3]


def test_source_gateway_authenticated_but_no_invented_sender_profile(recovery, monkeypatch):
    monkeypatch.setattr(c, 'configured_source', lambda: dict(gateway='foreign', profile='default'))
    with pytest.raises(OSError):
        run()
    assert not recovery[3]
    # The profile is not a cryptographic sending-profile claim. CP retained
    # canonical correlation, not an invented query sender_profile, owns recovery.
    monkeypatch.setattr(c, 'configured_source', lambda: dict(gateway='fixture-bb', profile='other'))
    assert run() == recovery[1]['receipt']


@pytest.mark.parametrize('token', [None, '', ' ', 1, False, {}, []])
def test_distinct_principal_required(recovery, monkeypatch, token):
    monkeypatch.setattr(c, 'get_secret_str', lambda key: token)
    with pytest.raises(Exception) as caught:
        run()
    assert type(caught.value) is OSError
    assert not recovery[3] and not recovery[4]


@pytest.mark.parametrize('identity', ['../query', {}, True, None, 'x' * 201])
def test_ids_only_before_external_access(recovery, identity):
    with pytest.raises((OSError, TypeError)):
        c.receipt(identity)
    assert not recovery[2] and not recovery[3]


def test_query_id_deterministic_not_arbitrary_valid_courier_id(recovery):
    query = recovery[0]
    query['id'] = 'hr-valid-but-not-frozen'
    recovery[5].read = lambda self, identity: query
    with pytest.raises(OSError):
        c.receipt(query['id'])
    assert not recovery[3]


def test_invalid_id_refused_before_configuration_or_records(recovery, monkeypatch):
    configured = []
    monkeypatch.setattr(c, 'configured_source', lambda: configured.append(True) or
                        dict(gateway='fixture-bb', profile='default'))
    with pytest.raises(OSError):
        c.receipt('../query')
    assert configured == []


@pytest.mark.parametrize('operation', ['not-uuid', '147dfb9b-518d-1a2e-aaf1-b574ec6334b5'])
def test_operation_uuid_even_with_matching_query_and_receipt(recovery, operation):
    query, result, _, requests, _, source = recovery
    query['args']['operation_id'] = result['receipt']['operation_id'] = operation
    query['id'] = 'bb-owner-receipt-' + operation
    source.read = lambda self, identity: query
    with pytest.raises((OSError, ValueError)):
        c.receipt(query['id'])
    assert not requests


def test_request_failure_is_single_unknown_not_definitive_refusal(recovery, monkeypatch, capsys):
    requests = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def request(self, *args, **kwargs):
            requests.append((args, kwargs))
            raise TimeoutError('private credentials must not escape')

    monkeypatch.setattr(c, 'ControlPlaneClient', Client)
    assert r.main(['receipt', QUERY]) == 3
    assert json.loads(capsys.readouterr().out) == dict(ok=False, retryable=True, error='unavailable')
    assert len(requests) == 1


def test_receipt_default_argv(recovery, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['private-cli', 'receipt', QUERY])
    assert r.main() == 0
    assert json.loads(capsys.readouterr().out) == dict(ok=True, result=recovery[1]['receipt'])


@pytest.mark.parametrize('kind', ['gateway', 'profile', 'custom', 'board', 'task', 'task-type'])
def test_invalid_local_coordinates_with_all_adjacent_matches(recovery, monkeypatch, kind):
    query, _, _, requests, _, source = recovery
    binding = query['args']['binding']
    profile = 'default'
    if kind == 'gateway':
        source.gateway = binding['owner_gateway'] = query['to_gw'] = ''
    if kind in ('profile', 'custom'):
        profile = '' if kind == 'profile' else 'custom'
        binding['owner_profile'] = profile
    if kind == 'board':
        binding['board'] = 'invalid board'
    if kind in ('task', 'task-type'):
        binding['task'] = 'invalid-task' if kind == 'task' else True
    monkeypatch.setattr(c, 'get_active_profile_name', lambda: profile)
    query['key'] = '/'.join((profile, str(binding['board']), str(binding['task'])))
    with pytest.raises(Exception) as caught:
        run()
    assert type(caught.value) is OSError
    assert not requests


@pytest.mark.parametrize('kind', ['binding-type', 'pair-label-limit', 'pair-value-limit'])
def test_defensive_guards_without_later_mismatch_masking(recovery, kind):
    args = recovery[0]['args']
    if kind == 'binding-type':
        args['binding'] = []
    else:
        key = 'label' if kind == 'pair-label-limit' else 'value'
        value = ' ' * (61 if key == 'label' else 121) + 'A'
        args['binding']['choices'][0][key] = args['choice'][key] = value
    with pytest.raises(Exception) as caught:
        run()
    assert type(caught.value) is OSError
    assert not recovery[3]


@pytest.mark.parametrize('argv', [[], ['receipt'], ['receipt', QUERY, '{}'], ['receipt', 'x'],
    ['receipt', QUERY.upper()], ['receipt', QUERY.replace('-4a2e-', '-1a2e-')],
    ['receipt', QUERY.replace('-aaf1-', '-7af1-')], ['owner'], ['unknown', QUERY]])
def test_cli_usage_never_reads(recovery, capsys, argv):
    assert r.main(argv) == 64
    assert json.loads(capsys.readouterr().out) == dict(ok=False, error='usage')
    assert not recovery[2] and not recovery[3]
