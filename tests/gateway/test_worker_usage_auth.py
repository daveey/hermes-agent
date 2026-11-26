"""Live-process authentication at usage handler; policy source adapter doubled. [daveey]"""
import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

from gateway.session_contract import SessionActor, SessionRef
from gateway.session_worker import _claim
from gateway.session_worker_usage import worker_usage_request
from hermes_cli.process_identity import worker_birth
import hermes_state_runtime as rt
from tests.gateway import test_worker_usage_receipts as receipt_tests
from tests.hermes_cli.test_kanban_usage_journal import records

two_stores, running = receipt_tests.two_stores, receipt_tests.running


@pytest.fixture
def live_claim(two_stores, monkeypatch, request):
    db, store, board = two_stores
    store._apply('execution.finish', {})
    profile = store.scope['profile_id']
    actor = SessionActor('worker', profile, frozenset({'worker:adopt'}), 'test-native-worker')
    authority = SimpleNamespace(db=db, profile_id=profile)
    connection = SimpleNamespace(authority=authority, actor=actor)
    ref = SessionRef(profile, store.scope['session_id'])
    process = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)
    request.addfinalizer(lambda: process.communicate(timeout=10))
    params = dict(store.scope, execution_id='live-authenticated-execution', pid=process.pid,
                  birth=worker_birth(psutil.Process(process.pid)), secret='fixture-private-secret-123',
                  sequence=1, operation='kanban.usage', payload={'action': 'begin_execution'})
    claim = _claim(connection, ref, params)
    assignment = {key: params[key] for key in ('execution_id', 'generation', 'session_id', 'epoch')}
    rt.register_worker_execution(db, **assignment, kind='compute', adoption_secret=claim)
    rt.adopt_worker_execution(db, **assignment, adoption_secret=claim)
    # Native policy lookup has separate source-adapter tests. Do not call this
    # proof of full native policy/transport integration.
    monkeypatch.setattr('gateway.session_worker_usage._binding', lambda owner, session: board[1])
    yield connection, ref, params, board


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
        await worker_usage_request(connection, ref, dict(params, **delta))
    assert records(board) == []
    answer = await worker_usage_request(connection, ref, params)
    assert answer['protocol'] == 2
    assert len(records(board)) == 1


@pytest.mark.asyncio
async def test_other_principal_cannot_replay_authenticated_usage(live_claim):
    connection, ref, params, board = live_claim
    await worker_usage_request(connection, ref, params)
    connection.actor = SessionActor('different-worker', connection.actor.profile_id,
                                   frozenset({'worker:adopt'}), 'different-native-worker')
    with pytest.raises(rt.RuntimeStoreError, match='permission_denied'):
        await worker_usage_request(connection, ref, params)
    assert len(records(board)) == 1
