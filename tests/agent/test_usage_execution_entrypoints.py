"""Real managed execute/store plus main/aux seams, fixture callbacks only. [daveey]

These prove staging, NOT native launch/socket, SDK exactness, sealing or activation.
"""
from contextlib import nullcontext
from dataclasses import replace
import json
import threading
from types import SimpleNamespace

import pytest

from agent import usage_execution as usage
from tests.gateway import test_worker_usage_receipts as receipt_tests
from tests.hermes_cli import test_kanban_usage_journal as journal_tests

journal_running = receipt_tests.running


@pytest.fixture
def running(journal_running):
    path, binding, execution = journal_running
    return path, binding, dict(execution, generation=1)


@pytest.fixture
def two_stores(running, tmp_path, monkeypatch):
    monkeypatch.setattr(usage, '_managed_required', False)
    from agent.runtime_session_store import RuntimeSessionStore
    from gateway.session_worker import stamp_worker_receipt
    from gateway.session_worker_usage import persist_usage
    from hermes_state import SessionDB
    import hermes_state_runtime as rt
    _, binding, execution = running
    db = SessionDB(db_path=tmp_path / 'entry-runtime.db')
    db.create_session(execution['session_id'], source='kanban')
    # Seed the admitted generation, not a fake zero-generation turn fence.
    db._conn.execute('UPDATE sessions SET runtime_generation=1 WHERE id=?', (execution['session_id'],))
    epoch = rt.begin_runtime_epoch(db, instance_id='fixture-owner')
    assignment = {key: execution[key] for key in ('execution_id', 'generation', 'session_id')}
    rt.register_worker_execution(db, epoch=epoch, **assignment, kind='compute', adoption_secret='private-fixture')
    adopted = rt.adopt_worker_execution(db, epoch=epoch, **assignment, adoption_secret='private-fixture')
    scope = dict(execution, epoch=epoch, profile_id=str(tmp_path), secret='private-fixture')
    def rpc(method, **params):
        assert method == 'worker.persist'
        if params['operation'] == 'kanban.usage':
            result = persist_usage(db, params, binding)
        else:
            result = rt.mutate_worker_execution(db, **{key: params[key] for key in (
                'epoch', 'execution_id', 'session_id', 'generation', 'sequence', 'operation', 'payload')})
        return stamp_worker_receipt(result, params)
    store = RuntimeSessionStore(rpc, scope, tmp_path / 'entry-outbox', adopted)
    try:
        yield db, store, running
    finally:
        if not store._outbox_owner.closed:
            store.close()
        db.close()


def main_call(monkeypatch, callback, *, stream=False, discarded=False, twice=False):
    from agent import turn_api_call as call
    agent = SimpleNamespace(provider='custom', model='fixture', api_mode='chat_completions', session_id='fixture',
        platform='cli', base_url='http://127.0.0.1:9', _interruptible_api_call=callback,
        _interruptible_streaming_api_call=lambda request, **kwargs: callback(request),
        _has_pending_redirect=lambda: discarded, clear_interrupt=lambda **kwargs: True,
        thinking_callback=None)
    monkeypatch.setattr(call, '_should_stream', lambda agent: stream)
    monkeypatch.setattr('agent.provider_retry_deadline.wait_restored', lambda *args: 'done')
    monkeypatch.setattr('agent.model_routing_request.validate_class_request', lambda *args, **kwargs: None)
    monkeypatch.setattr(call.update_pause_cancel, 'model_request_in_flight', lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(call.update_pause_cancel, 'model_yield_requested', lambda *args: False)
    def middleware(request, physical, **kwargs):
        changed = {**request, 'middleware-committed': True}
        if twice:
            physical(changed)
        return physical(changed)
    monkeypatch.setattr('hermes_cli.middleware.run_llm_execution_middleware', middleware)
    monkeypatch.setattr('agent.relay_llm.execute', lambda request, physical, **kwargs: physical(request))
    return call.perform_api_call(agent, api_kwargs={}, _original_api_kwargs={}, _llm_middleware_trace=[],
        _moa_prepared_request=None, _retry=SimpleNamespace(), thinking_spinner=None, retry_count=0,
        api_call_count=1, api_request_id='logical-fixture', effective_task_id='fixture', turn_id='turn', interrupted=False)


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('discarded', [False, True])
def test_main_physical_after_middleware_before_discard(two_stores, monkeypatch, stream, discarded):
    _, store, board = two_stores
    response = SimpleNamespace(usage={'cache_read_tokens': 121})
    def callback(request):
        assert request['middleware-committed'] is True
        assert journal_tests.records(board)[-1]['action'] == 'begin_request'
        return response
    with usage.execution_scope(store, protocol=2):
        verdict = main_call(monkeypatch, callback, stream=stream, discarded=discarded)
        assert journal_tests.records(board)[-1]['payload']['usage'] == {'cache_read_tokens': 121}
    assert verdict.action == ('break' if discarded else 'fallthrough')


def test_middlewares_two_callback_invocations_have_two_ordinals(two_stores, monkeypatch):
    _, store, board = two_stores
    with usage.execution_scope(store, protocol=2):
        main_call(monkeypatch, lambda request: SimpleNamespace(usage={'output_tokens': 4}), twice=True)
    assert journal_tests.records(board)[-1]['request_count'] == 2


@pytest.mark.parametrize('route', [False, True])
@pytest.mark.parametrize('asynchronous', [False, True])
@pytest.mark.asyncio
async def test_aux_physical_both_routes_and_async(two_stores, monkeypatch, route, asynchronous):
    from agent import auxiliary_client as aux
    _, store, board = two_stores
    monkeypatch.setattr('agent.model_routing_managed.verify_managed_auxiliary', lambda *args: None)
    monkeypatch.setattr('agent.auxiliary_wire.prepare_chat_messages', lambda client, kwargs: kwargs)
    monkeypatch.setattr(aux, '_relay_auxiliary_metadata', lambda **kwargs: ('fixture', 'fixture', {}) if route else None)
    monkeypatch.setattr(aux, '_run_protected_sync_provider_call', lambda callback, request: callback(request))
    monkeypatch.setattr('agent.relay_llm.execute_current', lambda request, callback, **kwargs: callback(request))
    async def execute_async(request, callback, **kwargs):
        return await callback(request)
    monkeypatch.setattr('agent.relay_llm.execute_current_async', execute_async)
    monkeypatch.setattr('agent.auxiliary_hooks.run_with_aux_hooks', lambda callback, **kwargs: callback())
    async def hooks_async(callback, **kwargs):
        return await callback()
    monkeypatch.setattr('agent.auxiliary_hooks.arun_with_aux_hooks', hooks_async)
    def physical(request):
        assert journal_tests.records(board)[-1]['action'] == 'begin_request'
        return SimpleNamespace(usage={'output_tokens': 5})
    async def physical_async(request):
        return physical(request)
    with usage.execution_scope(store, protocol=2):
        if asynchronous:
            await aux._relay_async_completion(None, {}, create=physical_async)
        else:
            aux._relay_sync_completion(None, {}, create=physical)
    assert journal_tests.records(board)[-1]['usage'] == {'output_tokens': 5}


def test_managed_execute_adopts_then_begins_before_credentials_and_factory(two_stores, tmp_path, monkeypatch):
    from agent import managed_worker as worker
    from tests.gateway.test_managed_turn_contract import assignment
    _, store, board = two_stores
    frame, (_, _, _, policy, _) = assignment(tmp_path, monkeypatch)
    frame.update(scope=dict(store.scope), usage_protocol=2)
    policy = replace(policy, source='kanban', kanban_json=json.dumps(board[1]))
    frame['policy'] = {**frame['policy'], 'source': 'kanban', 'kanban_json': policy.kanban_json}
    events, sent = [], []
    class RPC:
        def __call__(self, method, **params):
            assert method == 'worker.adopt'
            events.append('adopt')
            return {'owner_epoch': store.scope['epoch']}
        def close(self):
            events.append('rpc-close')
    class Controls:
        def __init__(self, *args):
            self.stopped = threading.Event()
            self.finish = threading.Event()
            self.finish.set()
        def approval(self, data):
            pytest.fail('unexpected approval')
        def clarify(self, data):
            pytest.fail('unexpected clarify')
    def hydrate(frame, rpc):
        events.append('credentials')
        assert journal_tests.records(board)[0]['action'] == 'begin_execution'
        usage.physical_call(lambda request: SimpleNamespace(usage={'output_tokens': 2}), {}, adapter='boot/fixture')
        return frame
    class Agent:
        def __init__(self, **kwargs):
            events.append('factory')
            usage.physical_call(lambda request: SimpleNamespace(usage={'output_tokens': 3}), {}, adapter='factory/fixture')
            self.provider, self.model = 'custom', 'fixture'
    def turns(agent, frame, history):
        events.append('turn')
        main_call(monkeypatch, lambda request: SimpleNamespace(usage={'cache_read_tokens': 1000}))
        return {'final_response': 'fixture', 'completed': True}
    monkeypatch.setattr(worker, 'bind_worker_policy', lambda frame: None)
    monkeypatch.setattr(worker, 'discover_profile_mcp', lambda policy: None)
    monkeypatch.setattr(worker, 'retire_agent', lambda agent: None)
    monkeypatch.setattr(worker, 'WorkerControls', Controls)
    monkeypatch.setattr('agent.runtime_session_store.WorkerRPC', lambda home: RPC())
    monkeypatch.setattr('agent.runtime_session_store.RuntimeSessionStore', lambda *args: store)
    monkeypatch.setattr(store, 'get_messages_as_conversation', lambda sid: [])
    monkeypatch.setattr('gateway.session_worker_credentials.hydrate_credentials', hydrate)
    monkeypatch.setattr('gateway.session_kanban.bind_worker_context', lambda frame: None)
    monkeypatch.setattr('agent.origin_managed_custody.bind_adopted_agent', lambda *args, **kwargs: None)
    monkeypatch.setattr('tools.process_registry.process_registry.recover_from_checkpoint', lambda **kwargs: None)
    monkeypatch.setattr('run_agent.AIAgent', Agent)
    monkeypatch.setattr('agent.title_generator.wait_for_title_upgrades', lambda: None)
    monkeypatch.setattr('gateway.session_kanban.run_worker_turns', turns)
    worker.execute(frame, SimpleNamespace(send=lambda kind, **payload: sent.append(kind)))
    assert events == ['adopt', 'credentials', 'factory', 'turn', 'rpc-close']
    assert sent == ['ready', 'result', 'finished']
    records = journal_tests.records(board)
    assert records[-1]['action'] == 'close_execution'
    assert records[-1]['request_count'] == 3 and records[-1]['exact'] is False
    assert records[-1]['usage'] == {'output_tokens': 5, 'cache_read_tokens': 1000}


def test_fatal_escapes_actual_constructor_recovery(two_stores, monkeypatch):
    from agent.managed_worker import _construct_agent
    _, store, _board = two_stores
    called = []
    def factory(**kwargs):
        called.append('factory')
        raise usage.AccountingFatal('fixture fatal')
    monkeypatch.setattr('gateway.session_worker_construct.worker_route', lambda *args: {})
    monkeypatch.setattr('hermes_cli.kanban_refusal_boundary.require_policy', lambda *args, **kwargs: None)
    with usage.execution_scope(store, protocol=2), pytest.raises(usage.AccountingFatal, match='fixture fatal'):
        _construct_agent({'policy': {'kanban_json': '{}'}}, factory, None)
    assert called == ['factory']


@pytest.mark.parametrize('route', [False, True])
def test_aux_stream_both_routes_keep_native_usage_before_fake_finalizer(two_stores, monkeypatch, route):
    from agent import auxiliary_client as aux
    _, store, board = two_stores
    monkeypatch.setattr('agent.model_routing_managed.verify_managed_auxiliary', lambda *args: None)
    monkeypatch.setattr('agent.auxiliary_wire.prepare_chat_messages', lambda client, kwargs: kwargs)
    monkeypatch.setattr(aux, 'bypass_chat_sdk_request_transform', lambda kwargs, client: kwargs)
    monkeypatch.setattr(aux, '_relay_auxiliary_metadata', lambda **kwargs: ('fixture', 'fixture', {}) if route else None)
    monkeypatch.setattr('agent.auxiliary_hooks.run_with_aux_hooks', lambda callback, **kwargs: callback())
    def relay(request, callback, **kwargs):
        assert kwargs['finalizer']() == {}  # deliberately not a usage-bearing result
        return callback(request)
    monkeypatch.setattr('agent.relay_llm.stream_current', relay)
    def create(**kwargs):
        assert journal_tests.records(board)[-1]['action'] == 'begin_request'
        return iter([SimpleNamespace(usage={'cache_read_tokens': 145})])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    with usage.execution_scope(store, protocol=2):
        list(aux._relay_sync_stream(client, {}))
    assert journal_tests.records(board)[-1]['usage'] == {'cache_read_tokens': 145}


@pytest.mark.parametrize('seam', ['main', 'aux'])
@pytest.mark.parametrize('when', ['begin_request', 'observe_request'])
def test_real_entrypoint_fatal_does_not_reenter_provider(two_stores, monkeypatch, seam, when):
    from agent import auxiliary_client as aux
    _, store, board = two_stores
    called, real = [], store._apply
    def fail(operation, payload):
        if payload['action'] == when:
            raise OSError('fixture accounting refusal')
        return real(operation, payload)
    def provider(request):
        called.append(request)
        return SimpleNamespace(usage={'output_tokens': 5})
    monkeypatch.setattr('agent.model_routing_managed.verify_managed_auxiliary', lambda *args: None)
    monkeypatch.setattr('agent.auxiliary_wire.prepare_chat_messages', lambda client, kwargs: kwargs)
    monkeypatch.setattr(aux, '_relay_auxiliary_metadata', lambda **kwargs: None)
    with usage.execution_scope(store, protocol=2):
        monkeypatch.setattr(store, '_apply', fail)
        with pytest.raises(usage.AccountingFatal, match='usage_persistence_failed'):
            if seam == 'main':
                main_call(monkeypatch, provider, twice=True)
            else:
                with aux.aux_interrupt_protection(cancel_check=lambda: False):
                    aux._relay_sync_completion(None, {}, create=provider)
        monkeypatch.setattr(store, '_apply', real)
    assert len(called) == (0 if when == 'begin_request' else 1)
    assert not any(r['action'] == 'close_execution' for r in journal_tests.records(board))
