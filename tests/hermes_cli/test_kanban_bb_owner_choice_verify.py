"""Synthetic frozen PR702 wire evidence; no runtime/user records or write authority."""
from tests._fixtures.kanban_sqlite import local_kanban_oracle
import copy
from dataclasses import FrozenInstanceError
import importlib
import io
import json
from pathlib import Path

import pytest

from hermes_cli.aurora_bb_binding.records import Records

v = importlib.import_module('hermes_cli.kanban_bb_owner_choice.verify')


@pytest.fixture
def evidence(monkeypatch):
    frozen = json.loads((Path(__file__).parent / 'fixtures/bb-owner-internal-v1.json').read_text())
    # PR702 illustrated only one pair. The subsequently frozen B2 addendum
    # requires 2..6 (also enforced by A/CP); keep the source fixture untouched
    # and explicitly extend this synthetic positive, never relax the validator.
    for key in ('choice_request', 'proof_request', 'binding_request'):
        value = frozen[key]['args']['binding'] if key == 'choice_request' else frozen[key]['result']
        binding = value['binding'] if key == 'proof_request' else value
        binding['choices'].append(dict(label='Use synthetic option B', value='option-b'))
    records = {}
    for key in ('choice_request', 'binding_request', 'proof_request'):
        record = copy.deepcopy(frozen[key])
        record.update(claims=1, created_at=0, done_at=1 if record['state'] == 'done' else None)
        records[record['id']] = record
    calls = []

    class Source:
        gateway = 'fixture-owner'

        def read(self, identity):
            calls.append(identity)
            return records[identity]

    monkeypatch.setattr(v, 'configured_source', lambda: copy.deepcopy(frozen['configured_source']))
    monkeypatch.setattr(v, 'get_active_profile_name', lambda: 'default')
    monkeypatch.setattr(v, 'Records', Source)
    return records, calls, Source


def run():
    return v.verify('hr-fixture-choice', 'hr-fixture-proof')


def edit(root, path, value):
    parts = path.split('.')
    for key in parts[:-1]:
        root = root[int(key)] if isinstance(root, list) else root[key]
    key = int(parts[-1]) if isinstance(root, list) else parts[-1]
    root[key] = value


def test_independent_read_only_detached_private_actor(evidence):
    records, calls, _ = evidence
    result = run()
    assert calls == ['hr-fixture-choice', 'hr-fixture-binding', 'hr-fixture-proof']
    assert result.task == 't_synthetic'
    assert json.loads(result.scope_json) == dict(gateway='fixture-owner', profile='default', board='default')
    assert 'actor' not in result.args_json and 'fixture-owner-person' not in repr(result)
    records['hr-fixture-choice']['args']['choice']['label'] = 'changed later'
    assert json.loads(result.args_json)['choice']['label'] == 'Use synthetic option A'
    with pytest.raises(FrozenInstanceError):
        result.task = 't_other'


def test_authentic_source_owns_actor_not_gateway_profile_claim(evidence):
    records, _, _ = evidence
    # A valid actor supplied by the independently authenticated B proof is B's
    # enrollment assertion. C must not invent a separate sending-profile claim.
    actor = records['hr-fixture-proof']['result']['actor']
    actor.update(node='another-enrolled-node', person='another-explicit-owner')
    assert run().task == 't_synthetic'


@pytest.mark.parametrize('result', [None, {'retryable': True}, False, 'progress'])
@pytest.mark.parametrize('state', ['leased', 'waiting'])
def test_live_progress_diagnostics_are_not_evidence(evidence, state, result):
    records, _, _ = evidence
    records['hr-fixture-choice'].update(state=state, result=result)
    assert run().task == 't_synthetic'


ENVELOPE = [
    ('id', 'other'), ('from', 'gw:foreign'), ('to_gw', 'foreign'), ('coll', 'sessions'),
    ('key', 'other/default/t_synthetic'), ('action', 'card-answer'), ('base_version', 0),
    ('claims', True), ('claims', -1), ('created_at', 0.0), ('created_at', -1),
]


@pytest.mark.parametrize('which', ['choice', 'binding', 'proof'])
@pytest.mark.parametrize('path,value', ENVELOPE)
def test_each_envelope_coordinate(evidence, which, path, value):
    records, _, _ = evidence
    edit(records['hr-fixture-' + which], path, value)
    with pytest.raises((OSError, ValueError, KeyError, TypeError)):
        run()


@pytest.mark.parametrize('state', ['queued', 'done', 'failed', 'expired', 'quarantined', None, 1])
def test_original_terminal_never_fresh_application(evidence, state):
    records, _, _ = evidence
    records['hr-fixture-choice']['state'] = state
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('which', ['binding', 'proof'])
@pytest.mark.parametrize('path,value', [('state', 'waiting'), ('state', 'failed'), ('done_at', None),
                                      ('done_at', False), ('done_at', -1), ('done_at', 1.0)])
def test_done_evidence_only(evidence, which, path, value):
    records, _, _ = evidence
    edit(records['hr-fixture-' + which], path, value)
    with pytest.raises(OSError):
        run()


def test_live_done_at_and_original_binding_empty_args(evidence):
    records, _, _ = evidence
    records['hr-fixture-choice']['done_at'] = 1
    with pytest.raises(OSError):
        run()
    records['hr-fixture-choice']['done_at'] = None
    records['hr-fixture-binding']['args'] = {'version': 1}
    with pytest.raises(OSError):
        run()


BAD_ARGS = [
    ('version', True), ('version', 1.0), ('version', 2), ('operation_id', 'not-a-uuid'),
    ('operation_id', '147dfb9b-518d-1a2e-aaf1-b574ec6334b5'),
    ('operation_id', '147DFB9B-518D-4A2E-AAF1-B574EC6334B5'),
    ('response_ref', None), ('response_ref', 'd58164c9-a342-10b5-8797-45b50864506b'),
    ('binding_request_id', 'hr-fixture-choice'), ('binding_request_id', 'hr-fixture-proof'),
    ('binding_request_id', '../unsafe'), ('binding', []), ('binding.version', True),
    ('binding.version', 1.0), ('binding.owner_gateway', 'foreign'), ('binding.owner_profile', 'other'),
    ('binding.board', None), ('binding.task', 'not-task'), ('binding.tenant', 'hermes'),
    ('binding.generation', 'a' * 63), ('binding.choices', []), ('binding.choices', {}),
    ('binding.choices.0.label', ''), ('binding.choices.0.label', ' ' * 61 + 'A'),
    ('binding.choices.0.value', 1), ('binding.choices.0.value', ' ' * 121 + 'A'),
    ('binding.choices.1.value', 'option-a'), ('choice', []), ('choice.label', 'different'),
    ('choice.value', 'option-b'), ('choice.value', True),
]


@pytest.mark.parametrize('path,value', BAD_ARGS)
def test_exact_declared_binding_and_types(evidence, path, value):
    records, _, _ = evidence
    edit(records['hr-fixture-choice']['args'], path, value)
    with pytest.raises((OSError, ValueError, KeyError, TypeError)):
        run()


@pytest.mark.parametrize('path', ['version', 'operation_id', 'response_ref', 'binding_request_id',
                                  'binding.generation', 'choice.value', 'provenance', 'choice_request_id',
                                  'recorded', 'actor.node', 'actor.person'])
@pytest.mark.parametrize('value', [None, False, 1, 1.0, {}, [], ''])
def test_every_proof_field_substitution(evidence, path, value):
    records, _, _ = evidence
    if path == 'version' and type(value) is int and value == 1:
        value = 2  # unchanged integer 1 is an equivalent input, not a negative
    edit(records['hr-fixture-proof']['result'], path, value)
    with pytest.raises((OSError, ValueError, KeyError, TypeError)):
        run()


@pytest.mark.parametrize('value', [False, 1.0, True])
def test_proof_version_and_recorded_are_not_coerced(evidence, value):
    records, _, _ = evidence
    records['hr-fixture-proof']['result']['version'] = value
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('args', [{'version': True, 'choice_request_id': 'hr-fixture-choice'},
                                 {'version': 1.0, 'choice_request_id': 'hr-fixture-choice'},
                                 {'version': 1, 'choice_request_id': 'other'}, {}])
def test_proof_child_original_correlation(evidence, args):
    records, _, _ = evidence
    records['hr-fixture-proof']['args'] = args
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('profile,gateway', [('custom', 'fixture-owner'), ('other', 'fixture-owner'),
                                           ('default', 'foreign'), ('', 'fixture-owner')])
def test_installed_receiving_route(evidence, monkeypatch, profile, gateway):
    _, _, source = evidence
    monkeypatch.setattr(v, 'get_active_profile_name', lambda: profile)
    source.gateway = gateway
    with pytest.raises((OSError, ValueError)):
        run()


@pytest.mark.parametrize('source', [dict(gateway='foreign', profile='default'),
                                    dict(gateway='fixture-bb', profile='other')])
def test_source_endpoint_pin(evidence, monkeypatch, source):
    monkeypatch.setattr(v, 'configured_source', lambda: source)
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('which,path', [
    ('choice', ''), ('choice', 'args'), ('choice', 'args.binding'), ('choice', 'args.choice'),
    ('binding', ''), ('proof', ''), ('proof', 'args'), ('proof', 'result'), ('proof', 'result.actor'),
])
@pytest.mark.parametrize('mode', ['missing', 'extra'])
def test_exact_shapes_no_sending_profile_or_authority_extensions(evidence, which, path, mode):
    records, _, _ = evidence
    target = records['hr-fixture-' + which]
    if path:
        for part in path.split('.'):
            target = target[part]
    if mode == 'extra':
        target['sender_profile'] = 'default'
    else:
        target.pop(next(iter(target)))
    with pytest.raises((OSError, ValueError, KeyError, TypeError)):
        run()


@pytest.mark.parametrize('first,second', [('../choice', 'proof'), ('choice', None), (True, 'proof'),
                                        ('same', 'same'), ('a' * 201, 'proof')])
def test_ids_only_no_caller_envelope(evidence, first, second):
    _, calls, _ = evidence
    with pytest.raises((OSError, ValueError)):
        v.verify(first, second)
    assert not calls


def test_binding_payload_must_match_independent_record(evidence):
    records, _, _ = evidence
    records['hr-fixture-binding']['result']['generation'] = 'f' * 64
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('path,value', BAD_ARGS)
def test_coordinated_invalid_evidence_not_just_mismatch(evidence, path, value):
    records, _, _ = evidence
    choice = records['hr-fixture-choice']
    edit(choice['args'], path, value)
    # Earlier malformed-argument guards must work even when every other
    # authenticated record agrees and correlation alone cannot reject it.
    args = choice['args']
    if path.startswith('binding.choices.0.'):
        args['choice'] = copy.deepcopy(args['binding']['choices'][0])
    proof = records['hr-fixture-proof']
    proof['result'].update(copy.deepcopy(args))
    records['hr-fixture-binding']['result'] = copy.deepcopy(args['binding'])
    proof['key'] = 'default/' + str(args['operation_id'])
    if path.startswith('binding.') and type(args['binding']) is dict:
        binding = args['binding']
        key = '/'.join(str(binding.get(k)) for k in ('owner_profile', 'board', 'task'))
        choice['key'] = records['hr-fixture-binding']['key'] = key
    with pytest.raises((OSError, ValueError, KeyError, TypeError)):
        run()


@pytest.mark.parametrize('value', [None, True, 1, {}, []])
def test_uuid_type_rejection_is_controlled(value):
    with pytest.raises(OSError):
        v.uuid4(value)


@pytest.mark.parametrize('value', [None, True, 1, [], {}])
def test_task_type_failure_is_controlled_before_regex(evidence, value):
    records, _, _ = evidence
    records['hr-fixture-choice']['args']['binding']['task'] = value
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('which,path', [('choice', 'args'), ('proof', 'result')])
def test_matching_field_array_is_not_an_object(evidence, which, path):
    records, _, _ = evidence
    record = records['hr-fixture-' + which]
    record[path] = list(record[path])
    # The iterable has exactly the right field names. Removing only the type
    # predicate must not turn this controlled rejection into incidental TypeError.
    with pytest.raises(OSError):
        run()


def test_inert_fresh_import_no_store_secret_config_or_network(tmp_path):
    import os
    import subprocess
    import sys

    root = str(Path(__file__).resolve().parents[2])
    code = f'''import sys,socket,sqlite3
sys.path.insert(0,{root!r})
def forbidden(*a,**k): raise AssertionError('external access during inert import')
socket.create_connection=forbidden
socket.socket.connect=forbidden
sqlite3.connect=forbidden
from hermes_cli import config_effective
from agent import secret_scope
config_effective.load_user_config_effective=forbidden
secret_scope.get_secret_str=forbidden
from hermes_cli.aurora_kanban import AuroraKanbanClient
AuroraKanbanClient._request=forbidden
from hermes_cli.aurora_bb_binding.records import Records
Records.__init__=forbidden
import hermes_cli.kanban_bb_owner_choice
print('inert')
'''
    env = dict(PATH=os.environ['PATH'], HOME=str(tmp_path), HERMES_HOME=str(tmp_path),
               HERMES_RUNTIME_DIR='', PYTHONDONTWRITEBYTECODE='1')
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code], env=env, cwd=tmp_path,
                            capture_output=True, text=True, timeout=40, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'inert'
    assert not list(tmp_path.rglob('*.db'))


@pytest.mark.parametrize('profile,gateway,board', [('custom', 'fixture-owner', 'default'),
                                               ('!bad', 'fixture-owner', 'default'),
                                               ('default', '!bad', 'default'),
                                               ('default', 'fixture-owner', '!bad')])
def test_coordinated_installed_route_still_must_be_valid(evidence, monkeypatch, profile, gateway, board):
    records, _, source = evidence
    monkeypatch.setattr(v, 'get_active_profile_name', lambda: profile)
    source.gateway = gateway
    for which in ('choice', 'binding'):
        records['hr-fixture-' + which]['to_gw'] = gateway
        records['hr-fixture-' + which]['key'] = profile + '/' + board + '/t_synthetic'
    records['hr-fixture-proof']['from'] = 'gw:' + gateway
    for binding in (records['hr-fixture-choice']['args']['binding'],
                    records['hr-fixture-binding']['result'], records['hr-fixture-proof']['result']['binding']):
        binding.update(owner_gateway=gateway, owner_profile=profile, board=board)
    with pytest.raises(OSError):
        run()


@pytest.mark.parametrize('identity', ['hr-fixture-choice', 'hr-fixture-proof'])
def test_alias_binding_id_refuses_before_second_record_read(evidence, identity):
    records, calls, _ = evidence
    records['hr-fixture-choice']['args']['binding_request_id'] = identity
    with pytest.raises(OSError):
        run()
    assert calls == ['hr-fixture-choice']


def test_records_read_boundary_strict_json_and_authenticated_get(evidence, monkeypatch):
    records, calls, _ = evidence
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            identity = request.full_url.rsplit('/', 1)[-1]
            return io.BytesIO(json.dumps({'request': records[identity]}).encode())

    class Wire(Records):
        def __init__(self):
            self.gateway, self.url, self.key, self.opener = 'fixture-owner', 'https://fixture.invalid', 'synthetic', Opener()

    monkeypatch.setattr(v, 'Records', Wire)
    assert run().task == 't_synthetic'
    assert not calls and len(requests) == 3
    assert all(r.method == 'GET' and r.headers['Authorization'] == 'Bearer synthetic' for r in requests)


@pytest.mark.parametrize('raw', [b'{"request":{},"request":{}}', b'{"request":{"id":NaN}}',
                               b'{"request":{"id":1e999}}', b'{"request":{},"extra":true}',
                               b'x' * (1024 * 1024 + 1)])
def test_records_read_boundary_rejects_ambiguous_bytes(evidence, monkeypatch, raw):
    class Opener:
        def open(self, request, timeout):
            return io.BytesIO(raw)

    class Wire(Records):
        def __init__(self):
            self.gateway, self.url, self.key, self.opener = 'fixture-owner', 'https://fixture.invalid', 'synthetic', Opener()

    monkeypatch.setattr(v, 'Records', Wire)
    with pytest.raises((OSError, ValueError)):
        run()
