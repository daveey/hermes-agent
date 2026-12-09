"""Fresh private CLI composition over real CP TCP and authenticated Records.read.

The owned HTTP fixture is synthetic; it does NOT qualify PostgreSQL or native
installation. It exercises actual argv, the literal __main__, and both transports.
"""
from tests._fixtures.kanban_sqlite import local_kanban_oracle
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize('mode', ['owner', 'bad-receipt', 'usage'])
def test_literal_module_main_default_argv(tmp_path, mode):
    root = str(Path(__file__).resolve().parents[2])
    fixture = str(Path(__file__).parent / 'fixtures/bb-owner-internal-v1.json')
    code = '''import copy,importlib,io,json,runpy,sys,threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
sys.path.insert(0,ROOT)
frozen=json.load(open(FIXTURE))
records={}
for key in ('choice_request','binding_request','proof_request'):
    record=copy.deepcopy(frozen[key])
    binding=record['args']['binding'] if key=='choice_request' else record['result']
    if key=='proof_request': binding=binding['binding']
    binding['choices'].append(dict(label='Use synthetic option B',value='option-b'))
    record.update(claims=1,created_at=0,done_at=1 if record['state']=='done' else None)
    records[record['id']]=record
reads=[];writes=[]
v=importlib.import_module('hermes_cli.kanban_bb_owner_choice.verify')
a=importlib.import_module('hermes_cli.kanban_bb_owner_choice.apply')
cp=importlib.import_module('hermes_cli.control_plane')
from hermes_cli.aurora_bb_binding.records import Records
class Opener:
    def open(self,request,timeout):
        assert request.method=='GET' and request.headers['Authorization']=='Bearer synthetic-records'
        identity=request.full_url.rsplit('/',1)[-1]
        reads.append(identity)
        return io.BytesIO(json.dumps({'request':records[identity]}).encode())
class Wire(Records):
    def __init__(self):
        self.gateway='fixture-owner';self.url='https://fixture.invalid';self.key='synthetic-records';self.opener=Opener()
v.Records=Wire
v.configured_source=lambda:frozen['configured_source']
v.get_active_profile_name=lambda:'default'
a.get_secret_str=lambda key:'synthetic-distinct-principal' if key=='HERMES_CP_BB_OWNER_CHOICE_TOKEN' else None
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_POST(self):
        assert self.path=='/v1/private/bb-owner-choice/record'
        assert self.headers['Authorization']=='Bearer synthetic-distinct-principal'
        assert self.headers.get('X-Hermes-Publisher-Token') is None
        payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert payload==dict(task='t_synthetic',args=records['hr-fixture-choice']['args'],choice_request_id='hr-fixture-choice',proof_request_id='hr-fixture-proof')
        writes.append(payload)
        reply=copy.deepcopy(frozen['canonical_receipt'])
        if MODE=='bad-receipt':reply['execution_started']=True
        raw=json.dumps({'receipt':reply}).encode()
        self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
thread=threading.Thread(target=server.serve_forever);thread.start()
cp.configured_url=lambda:'http://127.0.0.1:'+str(server.server_port)
sys.argv=['hermes_cli.kanban_bb_owner_choice_runtime','owner','hr-fixture-choice','hr-fixture-proof']
if MODE=='usage':sys.argv.append('{}')
try:
    try:runpy.run_module('hermes_cli.kanban_bb_owner_choice_runtime',run_name='__main__')
    except SystemExit as exc:exitcode=exc.code
finally:
    server.shutdown();server.server_close();thread.join(10)
assert not thread.is_alive()
assert exitcode=={'owner':0,'bad-receipt':3,'usage':64}[MODE]
assert reads==([] if MODE=='usage' else ['hr-fixture-choice','hr-fixture-binding','hr-fixture-proof'])
assert len(writes)==(0 if MODE=='usage' else 1)
'''
    prefix = f'ROOT={root!r}\nFIXTURE={fixture!r}\nMODE={mode!r}\n'
    env = dict(PATH=os.environ['PATH'], HOME=str(tmp_path), HERMES_HOME=str(tmp_path),
               HERMES_RUNTIME_DIR='', PYTHONDONTWRITEBYTECODE='1', HERMES_DISABLE_LAZY_INSTALLS='1')
    result = subprocess.run([sys.executable, '-I', '-B', '-c', prefix + code], env=env,
        cwd=tmp_path, capture_output=True, text=True, timeout=40, check=False)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    if mode == 'owner':
        assert out['ok'] is True and out['result']['execution_started'] is False
        assert out['result']['provenance'] == 'recorded_bb_owner_choice'
    elif mode == 'bad-receipt':
        assert out == dict(ok=False, retryable=True, error='unavailable')
    else:
        assert out == dict(ok=False, error='usage')
    assert not list(tmp_path.rglob('*.db'))


def test_fresh_import_is_inert(tmp_path):
    root = str(Path(__file__).resolve().parents[2])
    code = f'''import sys,socket,sqlite3
sys.path.insert(0,{root!r})
def forbidden(*a,**k):raise AssertionError('inert import external access')
socket.create_connection=forbidden
socket.socket.connect=forbidden
sqlite3.connect=forbidden
from hermes_cli import config_effective,control_plane
from agent import secret_scope
config_effective.load_user_config_effective=forbidden
secret_scope.get_secret_str=forbidden
control_plane.ControlPlaneClient.__init__=forbidden
from hermes_cli.aurora_bb_binding.records import Records
Records.__init__=forbidden
import hermes_cli.kanban_bb_owner_choice_runtime
print('inert')
'''
    env = dict(PATH=os.environ['PATH'], HOME=str(tmp_path), HERMES_HOME=str(tmp_path),
               HERMES_RUNTIME_DIR='', PYTHONDONTWRITEBYTECODE='1', HERMES_DISABLE_LAZY_INSTALLS='1')
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code], env=env, cwd=tmp_path,
                            capture_output=True, text=True, timeout=40, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'inert'
    assert not list(tmp_path.rglob('*.db'))
