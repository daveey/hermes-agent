"""Real loopback SDK / main worker / auxiliary transport accounting, no provider."""
from contextlib import nullcontext
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from types import MethodType, SimpleNamespace

import anthropic
import httpx
import pytest

from tests.agent import test_usage_anthropic as native
from tests.gateway import test_worker_usage_receipts as receipts
from tests.hermes_cli import test_kanban_usage_journal as journal

legacy_running = receipts.running
two_stores = receipts.two_stores


@pytest.fixture
def running(legacy_running):
    import os
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.kanban_usage_inventory import reserve
    path, binding, execution = legacy_running
    execution = dict(execution, pid=os.getpid())
    with connect_closing(path) as conn, kb.write_txn(conn):
        row = conn.execute("SELECT id,payload FROM task_events WHERE kind='worker_bound'").fetchone()
        conn.execute('UPDATE task_events SET payload=? WHERE id=?',
            (json.dumps(dict(json.loads(row[1]), usage_execution=execution)), row[0]))
        reserve(conn, binding, execution, 1)
    return path, binding, execution


@pytest.fixture
def server():
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['content-length'])))
            calls.append(body)
            value = native.sse().encode() if body.get('stream') else json.dumps(native.message()).encode()
            self.send_response(200)
            self.send_header('content-type', 'text/event-stream' if body.get('stream') else 'application/json')
            self.send_header('content-length', str(len(value)))
            self.end_headers()
            self.wfile.write(value)
        def log_message(self, *args):
            pass
    http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=http.serve_forever)
    thread.start()
    try:
        yield 'http://127.0.0.1:' + str(http.server_port), calls
    finally:
        http.shutdown()
        http.server_close()
        thread.join(10)
        assert not thread.is_alive()


def main_call(client, monkeypatch):
    from agent import turn_api_call as call, chat_completion_helpers as helpers, chat_completion_nonstream as worker
    from agent.client_lifecycle import ClientLifecycleMixin
    from run_agent import AIAgent
    agent = SimpleNamespace(provider='anthropic', model='fixture', api_mode='anthropic_messages',
        session_id='fixture', platform='cli', base_url=str(client.base_url), _disable_streaming=True,
        _anthropic_client=client, thinking_callback=None, _interrupt_requested=False,
        _has_pending_redirect=lambda: False, _touch_activity=lambda *args: None,
        _capture_anthropic_response_headers=lambda *args: None)
    agent._anthropic_messages_create = MethodType(ClientLifecycleMixin._anthropic_messages_create, agent)
    agent._interruptible_api_call = MethodType(AIAgent._interruptible_api_call, agent)
    monkeypatch.setattr(call, '_should_stream', lambda agent: False)
    monkeypatch.setattr(helpers, '_check_stale_giveup', lambda agent: None)
    monkeypatch.setattr(helpers, '_reset_stale_streak', lambda agent: None)
    monkeypatch.setattr(helpers, '_resolve_nonstream_watchdogs', lambda *args: SimpleNamespace(
        codex=False, ttfb_enabled=False, idle_enabled=False, stale_timeout=float('inf')))
    monkeypatch.setattr(worker._NonStreamRequest, '_emit_wait_notice', lambda *args, **kwargs: None)
    monkeypatch.setattr(worker._NonStreamRequest, '_pre_progress', lambda *args: False)
    monkeypatch.setattr(worker._NonStreamRequest, '_make_client', lambda *args, **kwargs: client)
    monkeypatch.setattr(helpers._RequestClientRegistry, 'close_once', lambda *args, **kwargs: None)
    monkeypatch.setattr('agent.model_routing_runtime.verify_agent_class_credentials', lambda *args: None)
    monkeypatch.setattr('agent.model_routing_managed.verify_main_sdk', lambda *args: None)
    monkeypatch.setattr('agent.model_routing_request.validate_class_request', lambda *args, **kwargs: None)
    monkeypatch.setattr('agent.provider_retry_deadline.wait_restored', lambda *args: 'done')
    monkeypatch.setattr(call.update_pause_cancel, 'model_request_in_flight', lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(call.update_pause_cancel, 'model_yield_requested', lambda *args: False)
    monkeypatch.setattr('hermes_cli.middleware.run_llm_execution_middleware', lambda request, physical, **kwargs: physical(request))
    monkeypatch.setattr('agent.relay_llm.execute', lambda request, physical, **kwargs: physical(request))
    kwargs = dict(model='fixture', max_tokens=10, messages=[])
    return call.perform_api_call(agent, api_kwargs=kwargs, _original_api_kwargs=kwargs,
        _llm_middleware_trace=[], _moa_prepared_request=None, _retry=SimpleNamespace(), thinking_spinner=None,
        retry_count=0, api_call_count=1, api_request_id='logical', effective_task_id='fixture', turn_id='fixture', interrupted=False)


@pytest.mark.parametrize('when', [None, 'begin_request', 'observe_request'])
def test_real_main_native_worker_socket_exact_and_fatal(two_stores, server, monkeypatch, when):
    from agent import usage_execution as usage, usage_anthropic as adapter
    _, store, board = two_stores
    endpoint, calls = server
    # ONLY native endpoint identity is substituted; actual supported SDK clone,
    # default nonretrying HTTP transport, socket and field parser are exercised.
    monkeypatch.setattr(adapter, '_native_endpoint', lambda client: True)
    real = store._apply
    def persist(operation, payload):
        if payload['action'] == when:
            raise OSError('fixture durable store failure')
        return real(operation, payload)
    with anthropic.Anthropic(api_key='fixture', base_url=endpoint,
            http_client=httpx.Client(trust_env=False), max_retries=2) as client:
        assert adapter._eligible(client)
        with usage.execution_scope(store, protocol=2):
            store._apply = persist
            try:
                if when:
                    with pytest.raises(usage.AccountingFatal, match='usage_persistence_failed'):
                        main_call(client, monkeypatch)
                else:
                    assert main_call(client, monkeypatch).response.content[0].text == 'ok'
            finally:
                store._apply = real
        assert client.max_retries == 2
    assert len(calls) == (0 if when == 'begin_request' else 1)
    records = journal.records(board)
    starts = [r for r in records if r.get('action') == 'begin_request']
    assert len(starts) == (0 if when == 'begin_request' else 1)
    if when is None:
        assert records[-1]['exact'] is True and records[-1]['request_count'] == 1
        assert records[-1]['usage']['cache_read_tokens'] == 1000
        assert_sealed_and_readmitted(board, monkeypatch)
    else:
        assert not any(r.get('action') == 'close_execution' for r in records)


@pytest.mark.parametrize('asynchronous', [False, True])
@pytest.mark.asyncio
async def test_real_aux_native_stream_socket(two_stores, server, monkeypatch, asynchronous):
    from agent import usage_execution as usage, usage_anthropic as adapter, auxiliary_client as aux
    _, store, board = two_stores
    endpoint, calls = server
    monkeypatch.setattr(adapter, '_native_endpoint', lambda client: True)
    monkeypatch.setattr('agent.model_routing_managed.verify_managed_auxiliary', lambda *args: None)
    monkeypatch.setattr('agent.model_routing_auxiliary_guard.verify_adapter_request', lambda *args: None)
    with anthropic.Anthropic(api_key='fixture', base_url=endpoint,
            http_client=httpx.Client(trust_env=False), max_retries=2) as client:
        wrapped = aux.AnthropicAuxiliaryClient(client, 'fixture', 'fixture', endpoint)
        with usage.execution_scope(store, protocol=2):
            kwargs = dict(model='fixture', max_tokens=10, messages=[])
            if asynchronous:
                result = await aux._relay_async_completion(aux.AsyncAnthropicAuxiliaryClient(wrapped), kwargs)
            else:
                result = aux._relay_sync_completion(wrapped, kwargs)
        assert result.choices[0].message.content == 'ok'
    assert len(calls) == 1 and calls[0]['stream'] is True
    records = journal.records(board)
    assert records[-1]['exact'] is True and records[-1]['request_count'] == 1
    assert records[-1]['usage']['cache_read_tokens'] == 1000
    assert_sealed_and_readmitted(board, monkeypatch)


def assert_sealed_and_readmitted(board, monkeypatch):
    from gateway.session_kanban import _record_worker_result
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.kanban_db_operator import reopen_done_task
    from hermes_cli.kanban_usage_accounting import pending
    path, binding, _ = board
    with connect_closing(path) as conn:
        kb.complete_task(conn, binding['task_id'], summary='fixture successful product')
    _record_worker_result(binding, 0, 'actual fixture product')
    with connect_closing(path) as conn:
        result = json.loads(conn.execute("SELECT payload FROM task_events WHERE kind='worker_result' ORDER BY id DESC LIMIT 1").fetchone()[0])
        assert result['usage_final'] is True
        assert result['usage']['cache_read_tokens'] == 1000
        assert result['usage']['input_tokens'] == 20
        assert result['usage']['output_tokens'] == 4
        assert pending(conn, binding['task_id']) == []
        assert reopen_done_task(conn, binding['task_id'], reason='fixture next product', actor='fixture') == 'ready'
        # This fixture stages UID schema, NOT a Board service. Exercise the
        # canonical local CAS only; real synced lease acceptance is separate.
        monkeypatch.setattr(kb._sync, 'board_mode', lambda conn: 'standalone')
        next_run = kb.claim_task(conn, binding['task_id'], claimer='fixture-next-owner')
        assert next_run is not None and next_run.current_run_id != binding['run_id']


def test_actual_production_native_builder_with_shared_pool(two_stores, server, monkeypatch):
    from agent import usage_execution as usage, usage_anthropic as adapter
    from agent.anthropic_adapter import build_anthropic_client
    _, store, board = two_stores
    endpoint, calls = server
    monkeypatch.setattr(adapter, '_native_endpoint', lambda client: True)
    for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.delenv(key, raising=False)
    with build_anthropic_client('fixture', base_url=endpoint) as client:
        assert adapter._eligible(client)
        with usage.execution_scope(store, protocol=2):
            assert main_call(client, monkeypatch).response.content[0].text == 'ok'
    assert len(calls) == 1
    assert journal.records(board)[-1]['exact'] is True
    assert_sealed_and_readmitted(board, monkeypatch)
