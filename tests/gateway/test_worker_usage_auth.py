"""Real source-policy/process/receipt route on disposable owner and board. [daveey]"""
from dataclasses import replace
import json
import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_authority import LiveSession
from gateway.session_contract import SessionActor, SessionRef
from gateway.session_local import LocalSessionAdapter
from gateway.session_policy import build_policy
from gateway.session_worker import _claim, worker_request
from hermes_cli.process_identity import worker_birth
import hermes_state_runtime as rt
from tests.hermes_cli import test_kanban_usage_journal as journal_tests

running = journal_tests.running


@pytest.fixture
def live_claim(owner, running, tmp_path, request):
    _, binding, execution = running
    session = execution['session_id']
    owner.db.create_session(session, source='kanban')
    source = SessionSource(Platform.LOCAL, 'usage-fixture-route')
    owner.sessions[session] = LiveSession(source, 'usage-fixture-route')
    adapter = LocalSessionAdapter(owner)
    adapter.register_source(source)
    policy = build_policy({'source': 'cli', 'cwd': str(tmp_path), 'model': 'fixture', 'toolsets': []}, {})
    adapter.policies[source.chat_id] = replace(policy, source='kanban', kanban_json=json.dumps(binding))
    owner.runner._adapter_for_source = lambda source: adapter
    actor = SessionActor('worker', owner.profile_id, frozenset({'worker:adopt'}), 'test-native-worker')
    connection = SimpleNamespace(authority=owner, actor=actor)
    ref = SessionRef(owner.profile_id, session)
    process = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)
    request.addfinalizer(lambda: process.communicate(timeout=10))
    params = dict(execution, epoch=owner.epoch, profile_id=owner.profile_id, pid=process.pid,
                  birth=worker_birth(psutil.Process(process.pid)), secret='fixture-private-secret-123',
                  sequence=1, operation='kanban.usage', payload={'action': 'begin_execution'})
    claim = _claim(connection, ref, params)
    assignment = {key: params[key] for key in ('execution_id', 'generation', 'session_id', 'epoch')}
    rt.register_worker_execution(owner.db, **assignment, kind='compute', adoption_secret=claim)
    rt.adopt_worker_execution(owner.db, **assignment, adoption_secret=claim)
    yield connection, ref, params, running


@pytest.mark.asyncio
@pytest.mark.parametrize(('delta', 'reason'), [
    ({'secret': 'another-private-secret-123'}, 'permission_denied'),
    ({'generation': 1}, 'stale_generation'),
    ({'birth': 0}, 'permission_denied'),
    ({'epoch': 0}, 'stale_epoch'),
    ({'task_id': 'caller-selected-task'}, 'invalid_params'),
    ({'payload': {'action': 'begin_execution', 'db': 'caller-selected-board'}}, 'invalid_params'),
])
async def test_usage_rejects_misbinding_before_first_board_write(live_claim, delta, reason):
    connection, ref, params, board = live_claim
    with pytest.raises(rt.RuntimeStoreError, match=reason):
        await worker_request(connection, ref, dict(params, **delta), operation='persist')
    assert journal_tests.records(board) == []
    answer = await worker_request(connection, ref, params, operation='persist')
    assert answer['protocol'] == 2
    assert answer['_receipt'] == dict(execution_id=params['execution_id'], sequence=1)
    assert len(journal_tests.records(board)) == 1


@pytest.mark.asyncio
async def test_other_principal_cannot_replay_authenticated_usage(live_claim):
    connection, ref, params, board = live_claim
    await worker_request(connection, ref, params, operation='persist')
    connection.actor = SessionActor('different-worker', connection.actor.profile_id,
                                   frozenset({'worker:adopt'}), 'different-native-worker')
    with pytest.raises(rt.RuntimeStoreError, match='permission_denied'):
        await worker_request(connection, ref, params, operation='persist')
    assert len(journal_tests.records(board)) == 1


@pytest.mark.asyncio
async def test_native_policy_identity_change_refuses_before_journal(live_claim):
    connection, ref, params, board = live_claim
    live = connection.authority.sessions[params['session_id']]
    live.source = SessionSource(Platform.LOCAL, live.source.chat_id)
    with pytest.raises(rt.RuntimeStoreError, match='usage_admitted_policy_required'):
        await worker_request(connection, ref, params, operation='persist')
    assert journal_tests.records(board) == []
