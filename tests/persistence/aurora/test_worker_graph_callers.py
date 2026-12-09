"""Public worker calls over the explicit owned-loopback four-domain CAS."""
import copy

import pytest

from tests.persistence.aurora.legacy._bindings import AuroraBindings
from tests.persistence.aurora.legacy._coordination import AuroraCoordination
from tests.persistence.aurora.legacy._worker_executions import AuroraWorkerExecutions
from tests.persistence.aurora.legacy._worker_graph_coordination import WorkerGraphCoordination
from persistence.authority.bindings import NewSessionBinding
from persistence.core.errors import AuthorityRefusal, CapabilityUnsupported
from persistence.workers.delegations import (
    WorkerDelegationChild, WorkerDelegationClaim, WorkerDelegationCompletion, WorkerDelegationDispatch,
)
from persistence.workers.executions import WorkerTurnLease
from tests.persistence.aurora import worker_graph_helpers as helpers
from tests.persistence.aurora import test_worker_graph_coordination as coordination_helpers

owned_graph = helpers.owned_graph
memory_only = coordination_helpers.memory_only
CLAIM = dict(epoch=1, execution_id='root', session_id='sid', generation=2)
SECRET = 'owned-adoption-secret'


def repositories(state):
    local = WorkerGraphCoordination(state.remote, read_only=False)
    return local, AuroraWorkerExecutions(local), AuroraBindings(local), AuroraCoordination.for_worker_graph(local)


def registered(state):
    local, repo, bindings, coord = repositories(state)
    repo.register(**CLAIM, kind='kanban', adoption_secret=SECRET)
    return local, repo, bindings, coord


def atomic_call(state, repo, name, sequence, **kwargs):
    before = copy.deepcopy(state.snapshot)
    count = state.replaces
    result = getattr(repo, name)(**CLAIM, sequence=sequence, **kwargs)
    assert state.replaces == count + 1
    assert state.snapshot['revisions'] == {d: r+1 for d, r in before['revisions'].items()}
    assert state.snapshot['workers']['executions'][0]['last_sequence'] == sequence
    assert state.snapshot['workers']['receipts'][-1]['sequence'] == sequence
    sent = state.requests[-1][1]
    assert sent['expected_revisions'] == before['revisions']
    assert set(sent) == {'expected_revisions', 'metadata', 'authority', 'ledger', 'workers'}
    for domain in ('metadata', 'authority', 'ledger', 'workers'):
        assert sent[domain] == state.snapshot[domain]
    return result


def test_public_worker_lifecycle_and_ledger_stream(owned_graph):
    state = owned_graph
    local, repo, _, _ = registered(state)
    assert repo.has_live_worker()
    assert repo.execution_session(execution_id='root') == 'sid'
    assert repo.execution_session(execution_id='') is None
    assert repo.execution_session(execution_id='absent') is None
    adopted = repo.adopt(**CLAIM, adoption_secret=SECRET)
    assert adopted.status.value == 'running'
    assert repo.claim_origin(execution_id='root', session_id='sid') == 'sid'
    assert repo.publication_target(**{k:v for k,v in CLAIM.items() if k != 'epoch'}, sequence=1,
                                   operation='turn.acquire', payload={}) == 'sid'
    worker = dict(worker_pid=123, worker_birth=1.0)
    dispatch = WorkerDelegationDispatch(delegation_id='d', task={'goal':'run'}, dispatched_at=1.0,
        session_key='key', parent_session_id='sid', origin_ui_session_id='sid', origin_session_id='sid')
    atomic_call(state, repo, 'dispatch_delegation', 1, dispatch=dispatch, owner_started_at=None, **worker)
    assert state.snapshot['ledger']['delegations'][0]['owner_execution_id'] == 'root'
    atomic_call(state, repo, 'record_delegation_child', 2,
                child=WorkerDelegationChild(delegation_id='d', entry={'task_index':0, 'ok':True}), **worker)
    view = atomic_call(state, repo, 'read_delegation', 3, delegation_id='d', **worker)
    assert view.state == 'running' and view.result['partial']
    completion = WorkerDelegationCompletion(event=dict(type='async_delegation', delegation_id='d',
        status='completed', completed_at=2.0, session_key='key', parent_session_id='sid',
        origin_ui_session_id='sid', origin_session_id='sid'), result={'answer':7})
    atomic_call(state, repo, 'complete_delegation', 4, completion=completion, **worker)
    assert repo.pending_delegation_event(execution_id='root', session_id='sid', delegation_id='d')['status'] == 'completed'
    claim = WorkerDelegationClaim(delegation_id='d', claim_id='claim')
    for sequence, name in enumerate(('claim_delegation_delivery', 'defer_delegation_delivery',
            'claim_delegation_delivery', 'release_delegation_delivery', 'claim_delegation_delivery',
            'ack_delegation_delivery'), 5):
        assert atomic_call(state, repo, name, sequence, claim=claim, **worker)
    assert repo.pending_delegation_event(execution_id='root', session_id='sid', delegation_id='d') is None
    assert not atomic_call(state, repo, 'drop_delegation_delivery', 11, claim=claim, **worker)
    atomic_call(state, repo, 'withdraw_delegation', 12, delegation_id='d', **worker)
    assert state.snapshot['ledger']['delegations'] == []
    child = atomic_call(state, repo, 'reserve_child', 13, secret='child-secret-123456', profile_id='p',
        pid=123, birth=1.0, principal='principal', max_concurrent_children=1, max_spawn_depth=3)
    assert child.child is not None
    refusal = atomic_call(state, repo, 'reserve_child', 14, secret='child-secret-123456', profile_id='p',
        pid=123, birth=1.0, principal='principal', max_concurrent_children=1, max_spawn_depth=3)
    assert refusal.refused == 'delegation_capacity'
    atomic_call(state, repo, 'finish', 15)
    assert not repo.has_live_worker()
    assert all(r['status']=='terminal' for r in state.snapshot['workers']['executions'])
    local.close()


def test_binding_history_and_worker_lease_share_fresh_graph(owned_graph):
    state = owned_graph
    local, repo, bindings, coord = repositories(state)
    entry = dict(session_id='sid', session_key='route', created_at='2026-01-01T00:00:00+00:00',
                 updated_at='2026-01-01T00:00:00+00:00', origin={'profile':'p', 'chat_id':'sid'})
    spec = NewSessionBinding(profile_id='p', principal_id='principal', request_id='request', session_id='sid',
        route='route', entry=entry, policy={'source':'cli', 'model':None, 'cwd':None, 'request_json':'{}'}, created_source='cli')
    assert bindings.reserve(epoch=1, binding=spec, owner=None).created
    assert not bindings.reserve(epoch=1, binding=spec, owner=None).created
    assert bindings.receipt('sid').session_id == 'sid'
    bindings.reset_target(epoch=1, parent_session_id='sid', entry=entry | {'session_id':'child'})
    assert bindings.lineage_owner('child') == 'sid'
    assert bindings.conversation_ids('child') == ['sid','child']
    assert bindings.target_has_history('sid')
    assert bindings.handoff_head('child') == ('sid','child')
    assert bindings.list_lineages()[0].lineage == ('sid','child')
    child_claim = CLAIM | {'session_id':'child'}
    repo.register(**child_claim, kind='kanban', adoption_secret=SECRET)
    before = copy.deepcopy(state.snapshot)
    lease = WorkerTurnLease(holder='graph-worker', ttl_seconds=60)
    assert repo.acquire_turn_lease(**child_claim, sequence=1, lease=lease)
    assert state.snapshot['workers']['turn_leases'][0]['conversation_id'] == 'sid'
    assert state.snapshot['revisions'] == {d:r+1 for d,r in before['revisions'].items()}
    sent = state.requests[-1][1]
    assert sent['authority'] == before['authority']
    assert sent['workers']['receipts'][0]['sequence'] == 1
    assert sent['workers']['executions'][0]['status'] == 'running'
    # Cleanup resolves BOTH target and actor from the same hydrated binding history.
    repo.cleanup_turn_lease(**child_claim, sequence=2, target_session_id='sid', holder=lease.holder)
    assert not state.snapshot['workers']['turn_leases']
    repo.finish(**child_claim, sequence=3)
    assert coord.request_handoff(session_id='child', platform='cli', require_settled=True)
    assert coord.has_pending_handoffs()
    assert coord.list_pending_handoffs()[0].session_id == 'child'
    assert coord.claim_handoff(session_id='child')
    coord.complete_handoff(session_id='child')
    assert coord.get_handoff(session_id='child').state == 'completed'
    assert not coord.has_pending_handoffs()
    assert bindings.end_idle(epoch=1, session_id='sid', target_id='child', reason='idle') == 1
    local.close()


@pytest.mark.parametrize('field,value,reason', [('generation',3,'stale_generation'),
    ('session_id','foreign','permission_denied'), ('owner_epoch',2,'stale_epoch')])
def test_conflict_refresh_rechecks_assignment(owned_graph, field, value, reason):
    state = owned_graph
    _, repo, _, _ = registered(state)
    count = state.replaces
    def competitor(s, body):
        if s.replaces == count+1:
            s.snapshot['revisions']['workers'] += 1
            s.snapshot['workers']['executions'][0][field] = value
    state.before_replace = competitor
    with pytest.raises(AuthorityRefusal) as error:
        repo.acquire_turn_lease(**CLAIM, sequence=1, lease=WorkerTurnLease(holder='h', ttl_seconds=60))
    assert error.value.reason == reason
    assert state.replaces == count+1
    assert not state.snapshot['workers']['receipts']
    assert not state.snapshot['workers']['turn_leases']


def test_conflict_refresh_observes_competing_ledger_completion(owned_graph):
    state = owned_graph
    _, repo, _, _ = registered(state)
    worker = dict(worker_pid=123, worker_birth=1.0)
    dispatch = WorkerDelegationDispatch(delegation_id='d', task={}, dispatched_at=1.0,
        session_key='key', parent_session_id='sid', origin_ui_session_id='sid', origin_session_id='sid')
    repo.dispatch_delegation(**CLAIM, sequence=1, dispatch=dispatch, owner_started_at=None, **worker)
    count = state.replaces
    def competitor(s, body):
        if s.replaces == count+1:
            s.snapshot['revisions']['ledger'] += 1
            s.snapshot['ledger']['delegations'][0]['state'] = 'completed'
            s.snapshot['ledger']['delegations'][0]['result_json'] = '{"competitor":true}'
    state.before_replace = competitor
    view = atomic_call_with_conflict(state, repo, worker)
    assert view.state == 'completed' and view.result == {'competitor':True}
    assert state.replaces == count+2
    assert state.snapshot['workers']['executions'][0]['last_sequence'] == 2


def atomic_call_with_conflict(state, repo, worker):
    return repo.read_delegation(**CLAIM, sequence=2, delegation_id='d', **worker)


@pytest.mark.parametrize('operation', ['transcript.append','session.create','compression.history'])
def test_unported_worker_operations_refuse_without_publication(owned_graph, operation):
    _, repo, _, _ = registered(owned_graph)
    count = owned_graph.replaces
    with pytest.raises(CapabilityUnsupported):
        repo.persist_operation(**CLAIM, sequence=1, operation=operation, payload={})
    assert owned_graph.replaces == count

@pytest.mark.parametrize('status,payload', [
    (200, {}), (200, None), (200, {'revisions': {}}),
    (200, {'revisions': dict.fromkeys(('metadata','authority','ledger','workers'), True)}),
    (200, b'not JSON'), (0, b''), (503, {'detail':'unknown'}),
    (422, {'detail':{'reason':'revision_conflict'}}),
    (409, {'detail':{'reason':'storage_unavailable'}}),
])
def test_committed_unknown_ack_does_not_replay_public_worker(owned_graph, status, payload):
    from persistence.core.errors import PersistenceError
    state = owned_graph
    _, repo, _, _ = registered(state)
    before = copy.deepcopy(state.snapshot)
    count = state.replaces
    state.replace_reply = status, payload
    with pytest.raises(PersistenceError):
        repo.acquire_turn_lease(**CLAIM, sequence=1, lease=WorkerTurnLease(holder='h', ttl_seconds=60))
    assert state.replaces == count+1
    assert state.snapshot['revisions'] == {d:r+1 for d,r in before['revisions'].items()}
    assert state.snapshot['workers']['executions'][0]['last_sequence'] == 1
    assert len(state.snapshot['workers']['receipts']) == 1
    state.replace_reply = None
    assert repo.acquire_turn_lease(**CLAIM, sequence=1, lease=WorkerTurnLease(holder='h', ttl_seconds=60))
    assert len(state.snapshot['workers']['receipts']) == 1


@pytest.mark.parametrize('cause_kind', ['none','spoof','wrong_status','actual'])
def test_public_worker_retry_requires_caused_control_plane_409(owned_graph, cause_kind):
    from hermes_cli.control_plane import ControlPlaneError
    from persistence.core.errors import AuthorityRefusal
    calls = []
    real = owned_graph.remote
    class Remote:
        def call(self, method, path, **body):
            calls.append(path)
            if path.endswith('/replace') and calls.count(path) == 1:
                cause = {'none':None, 'spoof':RuntimeError('409'),
                         'wrong_status':ControlPlaneError('wrong', status=422),
                         'actual':ControlPlaneError('conflict', status=409)}[cause_kind]
                raise AuthorityRefusal('revision_conflict') from cause
            return real.call(method, path, **body)
    repo = AuroraWorkerExecutions(WorkerGraphCoordination(Remote(), read_only=False))
    if cause_kind == 'actual':
        assert repo.register(**CLAIM, kind='kanban', adoption_secret=SECRET).session_id == 'sid'
        assert calls == ['worker-graph/read','worker-graph/replace']*2
        assert owned_graph.replaces == 1
    else:
        with pytest.raises(AuthorityRefusal):
            repo.register(**CLAIM, kind='kanban', adoption_secret=SECRET)
        assert calls == ['worker-graph/read','worker-graph/replace']
        assert owned_graph.replaces == 0


def test_graph_only_coordination_refuses_unported_hygiene_and_obligations(owned_graph):
    from persistence.core.errors import PersistenceError
    local, _, _, coord = repositories(owned_graph)
    assert not hasattr(local,'store_adapter') and not hasattr(local,'path')
    with pytest.raises(PersistenceError):
        coord.increment_hygiene_failure_streak(session_key='route')
    with pytest.raises(PersistenceError):
        coord.mark_obligation_delivered(obligation_id='unported')
    assert owned_graph.replaces == 0

@pytest.mark.parametrize('method,changes,reason', [
    ('register',{'session_id':'foreign'},'admission_conflict'),
    ('register',{'generation':3},'admission_conflict'),
    ('adopt',{'adoption_secret':'wrong'},'permission_denied'),
    ('adopt',{'generation':3},'stale_generation'),
    ('adopt',{'session_id':'foreign'},'permission_denied'),
])
def test_public_assignment_and_adoption_refusals(owned_graph, method, changes, reason):
    _, repo, _, _ = registered(owned_graph)
    before = copy.deepcopy(owned_graph.snapshot)
    kwargs = CLAIM | {'adoption_secret':SECRET} | changes
    if method == 'register':
        kwargs['kind'] = 'kanban'
    with pytest.raises(AuthorityRefusal) as error:
        getattr(repo, method)(**kwargs)
    assert error.value.reason == reason
    assert owned_graph.snapshot == before


def test_drop_pending_delivery_commits_receipt_and_ledger_together(owned_graph):
    state = owned_graph
    _, repo, _, _ = registered(state)
    worker = dict(worker_pid=123, worker_birth=1.0)
    dispatch = WorkerDelegationDispatch(delegation_id='d', task={}, dispatched_at=1.0,
        session_key='key', parent_session_id='sid', origin_ui_session_id='sid', origin_session_id='sid')
    atomic_call(state, repo, 'dispatch_delegation', 1, dispatch=dispatch, owner_started_at=None, **worker)
    completion = WorkerDelegationCompletion(event=dict(type='async_delegation', delegation_id='d',
        status='completed', completed_at=2.0, session_key='key', parent_session_id='sid',
        origin_ui_session_id='sid', origin_session_id='sid'), result={})
    atomic_call(state, repo, 'complete_delegation', 2, completion=completion, **worker)
    claim = WorkerDelegationClaim(delegation_id='d', claim_id='c')
    assert atomic_call(state, repo, 'claim_delegation_delivery', 3, claim=claim, **worker)
    assert atomic_call(state, repo, 'drop_delegation_delivery', 4, claim=claim, **worker)
    assert state.snapshot['ledger']['delegations'][0]['delivery_state'] == 'dropped'

@pytest.mark.parametrize('method', ['append_compression_transcript', 'append_transcript', 'clear_compression_cooldown', 'clear_session_activity', 'compact_transcript', 'compression_boundary', 'compression_history', 'compression_lineage_view', 'compression_session_context', 'compression_watermark', 'create_session', 'end_session', 'latest_conversation_role', 'lose_reservation', 'message_role', 'next_session_title', 'patch_session_sidecars', 'publish_compression_child', 'record_auxiliary_usage', 'record_compression_cooldown', 'record_usage', 'reopen_orphaned_compression', 'reserve_for_admission', 'restore_compression_cooldown', 'session_lifecycle', 'set_compression_fallback_streak', 'set_compression_ineffective_count', 'set_compression_recovery_deadline', 'set_latest_user_api_content', 'set_message_api_content', 'set_session_billing_route', 'set_session_system_prompt', 'set_session_title', 'set_session_title_source', 'set_session_tool_pin', 'set_user_message_content', 'touch_session_activity'])
def test_unported_protocol_verbs_explicitly_refuse(owned_graph, method):
    _, repo, _, _ = repositories(owned_graph)
    with pytest.raises(CapabilityUnsupported):
        getattr(repo, method)()
    assert owned_graph.reads == owned_graph.replaces == 0

def test_graph_only_pinned_store_method_refuses_explicitly(owned_graph):
    _, _, _, coord = repositories(owned_graph)
    result = None
    try:
        result = coord.list_pinned_subagents(max_resumable=4)
    except (CapabilityUnsupported, AttributeError) as exc:
        result = exc
    assert isinstance(result, CapabilityUnsupported)
    assert owned_graph.reads == owned_graph.replaces == 0