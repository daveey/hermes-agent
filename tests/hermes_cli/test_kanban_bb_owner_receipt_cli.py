"""Fresh receipt CLI with real Records decoder and CP TCP, synthetic only."""
from tests._fixtures.kanban_sqlite import local_kanban_oracle
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize('mode', ['present', 'absent', 'forged', 'usage', 'failure'])
def test_literal_receipt_cli_and_restart(tmp_path, mode):
    root = str(Path(__file__).resolve().parents[2])
    fixture = str(Path(__file__).parent / 'fixtures/bb-owner-internal-v1.json')
    code = '''import copy,importlib,io,json,runpy,sys,threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
sys.path.insert(0,ROOT)
frozen=json.load(open(FIXTURE))
query=copy.deepcopy(frozen['receipt_query'])
query['args']['binding']['choices'].append(dict(label='Use synthetic option B',value='option-b'))
query.update(state='waiting',claims=1,created_at=0,done_at=None,result=None)
reads=[];lookups=[]
c=importlib.import_module('hermes_cli.kanban_bb_owner_choice.receipt')
cp=importlib.import_module('hermes_cli.control_plane')
from hermes_cli.aurora_bb_binding.records import Records
class Opener:
    def open(self,request,timeout):
        assert request.method=='GET' and request.headers['Authorization']=='Bearer synthetic-records'
        identity=request.full_url.rsplit('/',1)[-1]
        assert identity==query['id']
        reads.append(identity)
        return io.BytesIO(json.dumps({'request':query}).encode())
class Wire(Records):
    def __init__(self):
        self.gateway='fixture-owner';self.url='https://fixture.invalid';self.key='synthetic-records';self.opener=Opener()
c.Records=Wire
c.configured_source=lambda:frozen['configured_source']
c.get_active_profile_name=lambda:'default'
c.get_secret_str=lambda key:'synthetic-principal' if key=='HERMES_CP_BB_OWNER_CHOICE_TOKEN' else None
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def do_POST(self):
        assert self.path=='/v1/private/bb-owner-choice/receipt'
        assert self.headers['Authorization']=='Bearer synthetic-principal'
        assert self.headers.get('X-Hermes-Publisher-Token') is None
        payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert payload==dict(task='t_synthetic',args=query['args'])
        lookups.append(payload)
        reply=copy.deepcopy(frozen['canonical_receipt'])
        if MODE=='absent':reply=None
        if MODE=='forged':reply['execution_started']=True
        raw=json.dumps({'receipt':reply}).encode()
        self.send_response(503 if MODE=='failure' else 200)
        self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
thread=threading.Thread(target=server.serve_forever);thread.start()
cp.configured_url=lambda:'http://127.0.0.1:'+str(server.server_port)
sys.argv=['hermes_cli.kanban_bb_owner_choice_runtime','receipt',query['id']]
if MODE=='usage':sys.argv.append('{}')
try:
    try:runpy.run_module('hermes_cli.kanban_bb_owner_choice_runtime',run_name='__main__')
    except SystemExit as exc:exitcode=exc.code
finally:
    server.shutdown();server.server_close();thread.join(10)
assert not thread.is_alive()
assert exitcode=={'present':0,'absent':3,'forged':3,'usage':64,'failure':3}[MODE]
assert reads==([] if MODE=='usage' else [query['id']])
assert len(lookups)==(0 if MODE=='usage' else 1)
'''
    prefix = f'ROOT={root!r}\nFIXTURE={fixture!r}\nMODE={mode!r}\n'
    env = dict(PATH=os.environ['PATH'], HOME=str(tmp_path), HERMES_HOME=str(tmp_path),
               HERMES_RUNTIME_DIR='', PYTHONDONTWRITEBYTECODE='1', HERMES_DISABLE_LAZY_INSTALLS='1')
    results = []
    for _ in range(2):
        result = subprocess.run([sys.executable, '-I', '-B', '-c', prefix + code], env=env,
            cwd=tmp_path, capture_output=True, text=True, timeout=40, check=False)
        assert result.returncode == 0, result.stderr
        results.append(json.loads(result.stdout))
    assert results[0] == results[1]
    if mode == 'present':
        assert results[0]['result']['execution_started'] is False
        assert results[0]['result']['operation_id'] == '147dfb9b-518d-4a2e-aaf1-b574ec6334b5'
    elif mode == 'usage':
        assert results[0] == dict(ok=False, error='usage')
    else:
        assert results[0] == dict(ok=False, retryable=True, error='unavailable')
    assert not list(tmp_path.rglob('*.db'))
