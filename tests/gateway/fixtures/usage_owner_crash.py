"""Real source owner SIGKILL boundaries; loopback-free, no metered callbacks."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import psutil

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionStore
from gateway.session_authority import SessionAuthority, LiveSession
from gateway.session_contract import SessionActor
from gateway.session_local import LocalSessionAdapter, stage_local_session
from gateway.session_local_recovery import local_source
from gateway.session_policy import build_policy
from gateway import session_worker_usage
from gateway.session_worker_reservation import reserve_admission_worker
from hermes_cli.process_identity import worker_birth
from hermes_state import SessionDB
from hermes_state_local import commit_local_session
from hermes_state_runtime import admit_session_input, begin_runtime_epoch, claim_session_input

home, binding_file, point = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
binding = dict(json.loads(binding_file.read_text()), usage_protocol=2)
db = SessionDB(home / 'state.db')
store = SessionStore(config=GatewayConfig(), sessions_dir=home / 'sessions')
store._db = db
runner = SimpleNamespace(_draining=False, session_store=store)
owner = SessionAuthority(runner, profile_id=str(home), instance_id='first', db=db,
                         epoch=begin_runtime_epoch(db, instance_id='first'))
runner.session_authority = owner
actor = SessionActor('fixture-native-owner', str(home), frozenset({'session:create'}), 'fixture')
params = {'source': 'cli', 'cwd': str(home), 'model': 'fixture', 'toolsets': [], 'request_id': 'crash-native'}
policy = replace(build_policy(params, {}), source='kanban', kanban_json=json.dumps(binding))
staged = stage_local_session(owner, actor, params, trusted_policy=policy)
commit_local_session(db, epoch=owner.epoch, receipt=staged)
sid = staged['session_id']
source = local_source(owner, sid, actor.subject)
owner.sessions[sid] = LiveSession(source, staged['route'])
adapter = LocalSessionAdapter(owner)
adapter.register_source(source)
adapter.policies[source.chat_id] = policy
runner._adapter_for_source = lambda source: adapter
admission = admit_session_input(db, epoch=owner.epoch, principal_id=actor.subject,
                                session_id=sid, request_id='crash-admission', payload={})
claim_session_input(db, epoch=owner.epoch, session_id=sid)
child = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def ready(scope):
    value = {k: v for k, v in scope.items() if k != 'secret'}
    value.update(epoch=owner.epoch, owner_pid=os.getpid())
    temporary = home / 'ready.tmp'
    temporary.write_text(json.dumps(value))
    temporary.replace(home / 'ready.json')
    sys.stdin.read()  # the test SIGKILLs this owner while its child remains held
    raise AssertionError('crash fixture released without SIGKILL')


original = session_worker_usage.reserve_required_root


def board_committed(authority, scope):
    original(authority, scope)
    ready(scope)


if point == 'board_before_runtime':
    session_worker_usage.reserve_required_root = board_committed
try:
    scope = reserve_admission_worker(owner, admission_id=admission['admission_id'], process=child,
                                     principal_id=actor.subject, hello={
                                         'type': 'hello', 'pid': child.pid,
                                         'birth': worker_birth(psutil.Process(child.pid)), 'ancestors': [os.getpid()]})
    ready(scope)
finally:
    child.communicate(timeout=10)
    db.close()
