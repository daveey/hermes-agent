"""Frozen request-ID CLI, authenticated courier and canonical-only binding guards."""
import copy
import io
import inspect
import json
from pathlib import Path
import subprocess
import sys

from unittest.mock import Mock
import urllib.error

import pytest

from hermes_cli.aurora_bb_binding import records, runtime
from hermes_cli.control_plane import ControlPlaneError

SCOPE = dict(gateway='owner', profile='default', board='work')
REQUEST = dict(id='hr-one', **{'from': 'gw:source'}, to_gw='owner', coll='tasks',
               key='default/work/t_one', action='bb-owner-binding', args={}, base_version=None)
BINDING = dict(version=1, owner_gateway='owner', owner_profile='default', board='work',
               task='t_one', tenant='babybear', generation='a' * 64,
               choices=[dict(label='Yes', value='yes'), dict(label='No', value='no')])


@pytest.fixture
def producer(monkeypatch):
    courier = Mock(gateway='owner')
    courier.read.return_value = copy.deepcopy(REQUEST)
    client = Mock()
    client._request.return_value = dict(binding=copy.deepcopy(BINDING))
    monkeypatch.setattr(runtime, 'configured_source', lambda: dict(gateway='source', profile='native'))
    monkeypatch.setattr(runtime, 'Records', lambda: courier)
    monkeypatch.setattr(runtime, 'get_active_profile_name', lambda: 'default')
    monkeypatch.setattr(runtime, 'get_secret_str', lambda key: 'test-publisher')
    monkeypatch.setattr(runtime, 'AuroraKanbanClient', lambda: client)
    return courier, client


def test_only_canonical_cp_and_exact_private_projection(producer):
    courier, client = producer
    assert runtime.produce('hr-one') == BINDING
    courier.read.assert_called_once_with('hr-one')
    client._request.assert_called_once_with('POST', '/v1/cards/t_one/bb-owner-binding',
        body=SCOPE, publisher_token='test-publisher')


BAD_REQUESTS = [('id', 'hr-other'), ('from', 'gw:foreign'), ('base_version', 0),
    ('to_gw', 'foreign'), ('coll', 'sessions'), ('action', 'card-answer'),
    ('args', {'binding': BINDING}), ('key', 'other/work/t_one'), ('key', 'custom/work/t_one'),
    ('key', 'default/work/t_one/extra'), ('key', 'default/../t_one'), ('key', 'default/work/bad'),
    ('key', None), ('base_version', 'absent')]


@pytest.mark.parametrize('field,value', BAD_REQUESTS)
def test_courier_envelope_refusal_precedes_cp(producer, field, value):
    courier, client = producer
    courier.read.return_value[field] = value
    if value == 'absent':
        del courier.read.return_value[field]
    with pytest.raises(records.BindingRefused):
        runtime.produce('hr-one')
    client._request.assert_not_called()


@pytest.mark.parametrize('profile', ['custom', 'work'])
def test_current_profile_cannot_be_supplied_by_request(producer, monkeypatch, profile):
    monkeypatch.setattr(runtime, 'get_active_profile_name', lambda: profile)
    with pytest.raises(records.BindingRefused):
        runtime.produce('hr-one')
    producer[1]._request.assert_not_called()


@pytest.mark.parametrize('source', [None, {}, {'gateway': 'source'},
    {'gateway': 'source', 'profile': 'native', 'extra': 1}, {'gateway': '', 'profile': 'native'},
    {'gateway': 'source', 'profile': '*'}, {'gateway': 'source', 'profile': 1}])
def test_missing_or_malformed_source_never_defaults(monkeypatch, source):
    monkeypatch.setattr(runtime, 'load_user_config_effective', lambda **kw: {'bb_owner_response': {'source': source}})
    with pytest.raises(OSError):
        runtime.configured_source()


def test_real_supported_config_reader_and_inert_default(monkeypatch, tmp_path):
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG['bb_owner_response'] == {'source': None}
    from hermes_cli import config_effective
    config_path = tmp_path / 'config.yaml'
    config_path.write_text('bb_owner_response:\n  source:\n    gateway: source\n    profile: native\n')
    monkeypatch.setattr(runtime, 'load_user_config_effective', lambda **kw: config_effective.load_user_config_effective(config_path, **kw))
    assert runtime.configured_source() == dict(gateway='source', profile='native')


BAD_BINDINGS = [('version', True), ('owner_gateway', 'foreign'), ('owner_profile', 'work'),
    ('board', 'other'), ('task', 't_other'), ('tenant', 'other'), ('generation', 'A' * 64),
    ('generation', None), ('choices', []), ('choices', [{}]),
    ('choices', [{'label': 'a', 'value': 'x'}, {'label': 'b', 'value': 'x'}]),
    ('choices', [{'label': ' ', 'value': 'x'}, {'label': 'b', 'value': 'y'}]),
    ('choices', [{'label': 'a', 'value': ' '}, {'label': 'b', 'value': 'y'}]),
    ('choices', [{'label': 'a', 'value': 'x', 'extra': True}, {'label': 'b', 'value': 'y'}])]


@pytest.mark.parametrize('field,value', BAD_BINDINGS)
def test_canonical_projection_failures_remain_retryable(producer, field, value):
    producer[1]._request.return_value['binding'][field] = value
    with pytest.raises(OSError):
        runtime.produce('hr-one')


def test_no_raw_ask_or_missing_publisher_acceptance(producer, monkeypatch):
    producer[1]._request.return_value['binding']['ask'] = {'private': 'never transport'}
    with pytest.raises(OSError):
        runtime.produce('hr-one')
    monkeypatch.setattr(runtime, 'get_secret_str', lambda key: None)
    producer[1]._request.reset_mock()
    with pytest.raises(OSError):
        runtime.produce('hr-one')
    producer[1]._request.assert_not_called()


@pytest.mark.parametrize('failure,code', [
    (records.BindingRefused('courier_record_invalid'), 2), (OSError('SECRET'), 3),
    (ControlPlaneError('SECRET', status=409, detail={'detail': {'code': 'bb_binding_ask_ineligible'}}), 2),
    (ControlPlaneError('SECRET', status=403), 3), (ControlPlaneError('SECRET', status=500), 3),
    (ValueError('SECRET'), 1)])
def test_protocol_sanitizes_errors(monkeypatch, capsys, failure, code):
    monkeypatch.setattr(runtime, 'produce', Mock(side_effect=failure))
    assert runtime.main(['hr-one']) == code
    output = capsys.readouterr()
    assert 'SECRET' not in output.out + output.err
    assert json.loads(output.out)['ok'] is False


@pytest.fixture
def courier(monkeypatch, tmp_path):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(dict(gateway='owner', hub_url='https://example.test')))
    (tmp_path / 'gateway.key').write_text('fixture-credential')
    monkeypatch.setenv('HERMES_MAIL_CONFIG', str(path))
    return records.Records()


def open_bytes(courier, raw):
    courier.opener = Mock()
    courier.opener.open.return_value = io.BytesIO(raw)
    return courier


def test_actual_credentialed_bounded_read_and_no_redirect(courier):
    open_bytes(courier, json.dumps({'request': REQUEST}).encode())
    assert courier.read('hr-one') == REQUEST
    req = courier.opener.open.call_args.args[0]
    assert req.full_url == 'https://example.test/v2/sync/requests/hr-one'
    assert req.get_header('Authorization') == 'Bearer fixture-credential'
    assert records.NoRedirect().redirect_request(req, None, 302, '', {}, 'https://foreign.test') is None


@pytest.mark.parametrize('raw', [b'{"request":{},"request":{}}', b'[]', b'{}', b'null',
    b'{"request":{"id":"hr-one","args":{"x":NaN}}}',
    b'{"request":{"id":"hr-one","args":{"x":1e999}}}', b'\xff', b'x' * (1024 * 1024 + 1),
    b'{"request":{"id":"hr-other"}}', b'{"request":{"id":"hr-one","unknown":1}}'])
def test_strict_courier_json_refuses(courier, raw):
    open_bytes(courier, raw)
    with pytest.raises(records.BindingRefused):
        courier.read('hr-one')


@pytest.mark.parametrize('request_id', ['', '../x', 'a/b', 'x' * 201, None])
def test_request_id_checked_before_network(courier, request_id):
    open_bytes(courier, b'')
    with pytest.raises(records.BindingRefused):
        courier.read(request_id)
    courier.opener.open.assert_not_called()


@pytest.mark.parametrize('status,exc', [(404, records.BindingRefused), (401, OSError), (503, OSError)])
def test_courier_http_classification(courier, status, exc):
    courier.opener = Mock()
    courier.opener.open.side_effect = urllib.error.HTTPError('https://example.test', status, 'secret', {}, None)
    with pytest.raises(exc):
        courier.read('hr-one')


# Mutation cases replace executable functions, never imported/captured aliases.
@pytest.mark.parametrize('old,field,value', [
    ("record.get('from') != 'gw:' + source['gateway']", 'from', 'gw:foreign'),
    ("record.get('to_gw') != gateway", 'to_gw', 'foreign'),
    ("'base_version' not in record or record['base_version'] is not None", 'base_version', 1),
    ("record.get('action') != 'bb-owner-binding'", 'action', 'card-answer'),
    ("record.get('args') != {}", 'args', {'choice': 'yes'}),
    ("route[0] != profile", 'key', 'other/work/t_one'),
    ("record.get('coll') != 'tasks'", 'coll', 'sessions'),
    ("record.get('id') != request_id", 'id', 'hr-other')])
def test_route_guard_mutants_killed(producer, monkeypatch, old, field, value):
    source = inspect.getsource(runtime.scope_for)
    assert source.count(old) == 1
    namespace = dict(runtime.__dict__)
    exec(compile(source.replace(old, 'False'), '<behavioral-mutant>', 'exec'), namespace)
    monkeypatch.setattr(runtime, 'scope_for', namespace['scope_for'])
    with pytest.raises(Failed):
        test_courier_envelope_refusal_precedes_cp(producer, field, value)


Failed = pytest.fail.Exception


@pytest.mark.parametrize('old,field,value', [
    ("type(value.get('version')) is not int", 'version', True),
    ("any(value.get(k) != v for k, v in expected.items())", 'owner_gateway', 'foreign'),
    ("not re.fullmatch(r'[0-9a-f]{64}', value['generation'])", 'generation', 'A' * 64),
    ("not 2 <= len(value['choices']) <= 6", 'choices', []),
    ("set(c) != {'label', 'value'}", 'choices', [{'label':'a','value':'x','extra':1},{'label':'b','value':'y'}]),
    ("not 0 < len(c['label'].strip()) <= 60", 'choices', [{'label':' ','value':'x'},{'label':'b','value':'y'}]),
    ("not 0 < len(c['value'].strip()) <= 120", 'choices', [{'label':'a','value':' '},{'label':'b','value':'y'}]),
    ("len({c['value'].strip() for c in value['choices']}) != len(value['choices'])", 'choices', [{'label':'a','value':'x'},{'label':'b','value':'x'}])])
def test_projection_guard_mutants_killed(producer, monkeypatch, old, field, value):
    source = inspect.getsource(runtime.checked_binding)
    assert source.count(old) == 1
    namespace = dict(runtime.__dict__)
    exec(compile(source.replace(old, 'False'), '<behavioral-mutant>', 'exec'), namespace)
    monkeypatch.setattr(runtime, 'checked_binding', namespace['checked_binding'])
    with pytest.raises(Failed):
        test_canonical_projection_failures_remain_retryable(producer, field, value)


@pytest.mark.parametrize('mode', ['module', 'cli', 'import'])
def test_real_frozen_entrypoints_inert_import(tmp_path, mode):
    root = Path(__file__).resolve().parents[2]
    setup = f'''import sys,runpy,socket,sqlite3
sys.path.insert(0,{str(root)!r})
socket.create_connection=lambda *a,**k: (_ for _ in ()).throw(AssertionError('live network forbidden'))
sqlite3.connect=lambda *a,**k: (_ for _ in ()).throw(AssertionError('SQLite forbidden'))
'''
    if mode == 'import':
        code = setup + "import hermes_cli.kanban_bb_binding_runtime; print('inert')"
    else:
        code = setup + f'''
from hermes_cli.aurora_bb_binding import runtime as r
r.configured_source=lambda:dict(gateway='source',profile='native')
r.Records=lambda:type('R',(),{{'gateway':'owner','read':lambda self,rid:{REQUEST!r}}})()
r.get_active_profile_name=lambda:'default'
r.get_secret_str=lambda key:'fixture'
r.AuroraKanbanClient=lambda:type('C',(),{{'_request':lambda self,*a,**k:{{'binding':{BINDING!r}}}}})()
'''
        if mode == 'module':
            code += "sys.argv=['hermes_cli.kanban_bb_binding_runtime','hr-one']; runpy.run_module('hermes_cli.kanban_bb_binding_runtime',run_name='__main__')"
        else:
            code += f"sys.argv=['hermes','--run-module','hermes_cli.kanban_bb_binding_runtime','hr-one']; from hermes_cli._launchers import _launcher_script; from pathlib import Path; exec(_launcher_script('hermes',Path({str(root)!r}),None))"
    import os
    env = dict(PATH=os.environ['PATH'], HOME=str(tmp_path), HERMES_HOME=str(tmp_path),
               HERMES_RUNTIME_DIR='', PYTHONDONTWRITEBYTECODE='1')
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code], env=env,
                            capture_output=True, text=True, timeout=40, cwd=tmp_path, check=False)
    assert result.returncode == 0, result.stderr
    if mode == 'import':
        assert result.stdout.strip() == 'inert'
    else:
        assert json.loads(result.stdout) == {'ok': True, 'result': BINDING}
    assert not list(tmp_path.rglob('*.db'))
