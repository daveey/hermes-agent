"""Native single-attempt accounting; real SDK models/HTTP, disposable stores only."""
import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from tests.gateway import test_worker_usage_receipts as receipts
from tests.hermes_cli import test_kanban_usage_journal as journal

running = receipts.running
two_stores = receipts.two_stores


def message(*, omit=None):
    usage = dict(input_tokens=20, output_tokens=4, cache_read_input_tokens=1000,
                 cache_creation_input_tokens=0)
    usage.pop(omit, None)
    return dict(id='msg_fixture', type='message', role='assistant', model='fixture',
                content=[dict(type='text', text='ok')], stop_reason='end_turn',
                stop_sequence=None, usage=usage)


def client_with_handler(handler):
    return anthropic.Anthropic(api_key='fixture-not-a-secret', max_retries=2,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_native_attempt_exact_fields_and_scoped_retry_copy(two_stores, monkeypatch):
    from agent import usage_anthropic as adapter, usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message
    _, store, board = two_stores
    calls = []
    def handler(request):
        assert journal.records(board)[-1]['action'] == 'begin_request'
        calls.append(request)
        return httpx.Response(200, json=message())
    with client_with_handler(handler) as client:
        # Only the physical transport is replaced; production refuses custom transports.
        monkeypatch.setattr(adapter, '_transport_single_attempt', lambda value: True)
        with usage.execution_scope(store, protocol=2):
            result = create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]), prefer_stream=False)
        assert result.content[0].text == 'ok'
        assert client.max_retries == 2
    records = journal.records(board)
    assert len(calls) == 1
    assert [r['payload']['coverage'] for r in records if r['action'] == 'begin_request'] == ['single_attempt']
    assert records[-1]['exact'] is True
    assert records[-1]['usage'] == dict(input_tokens=20, output_tokens=4, cache_read_tokens=1000, cache_write_tokens=0)


@pytest.mark.parametrize('omit', ['cache_creation_input_tokens', 'cache_read_input_tokens'])
def test_missing_sdk_defaults_never_complete(two_stores, monkeypatch, omit):
    from agent import usage_anthropic as adapter, usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message
    _, store, board = two_stores
    monkeypatch.setattr(adapter, '_transport_single_attempt', lambda value: True)
    with client_with_handler(lambda request: httpx.Response(200, json=message(omit=omit))) as client:
        with usage.execution_scope(store, protocol=2):
            create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]), prefer_stream=False)
    assert journal.records(board)[-1]['exact'] is False
    missing = 'cache_write_tokens' if omit == 'cache_creation_input_tokens' else 'cache_read_tokens'
    assert missing not in journal.records(board)[-1]['usage']


def test_sdk_retry_disabled_before_first_transport_and_failure_stays_unknown(two_stores, monkeypatch):
    from agent import usage_anthropic as adapter, usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message
    _, store, board = two_stores
    monkeypatch.setattr(adapter, '_transport_single_attempt', lambda value: True)
    calls = []
    def fail(request):
        calls.append(request)
        return httpx.Response(500, json={'error': {'type': 'api_error', 'message': 'fixture'}})
    with client_with_handler(fail) as client, usage.execution_scope(store, protocol=2):
        with pytest.raises(anthropic.InternalServerError):
            create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]), prefer_stream=False)
        assert client.max_retries == 2
    assert len(calls) == 1
    assert journal.records(board)[-1]['exact'] is False


def test_compatible_endpoint_and_custom_transport_are_opaque(two_stores):
    from agent import usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message
    _, store, board = two_stores
    with client_with_handler(lambda request: httpx.Response(200, json=message())) as client:
        client.base_url = 'https://compatible.invalid'
        with usage.execution_scope(store, protocol=2):
            create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]), prefer_stream=False)
    assert journal.records(board)[-1]['exact'] is False
    starts = [r for r in journal.records(board) if r['action'] == 'begin_request']
    assert len(starts) == 1 and starts[0]['payload']['coverage'] == 'opaque'


def test_fatal_inside_actual_nonstream_worker_reaches_caller(monkeypatch):
    from agent import chat_completion_nonstream as nonstream, usage_execution as usage
    agent = SimpleNamespace(api_mode='anthropic_messages', _touch_activity=lambda *args: None,
                            _interrupt_requested=False)
    wd = SimpleNamespace(codex=False, ttfb_enabled=False, idle_enabled=False, stale_timeout=float('inf'))
    monkeypatch.setattr(nonstream.h, '_resolve_nonstream_watchdogs', lambda *args: wd)
    monkeypatch.setattr(nonstream._NonStreamRequest, '_emit_wait_notice', lambda *args, **kwargs: None)
    monkeypatch.setattr(nonstream._NonStreamRequest, '_pre_progress', lambda *args: False)
    error = usage.AccountingFatal('fixture-persist-failure')
    calls = []
    def fail(*args, **kwargs):
        calls.append(True)
        raise error
    monkeypatch.setattr(nonstream.h, '_dispatch_nonstreaming_api_request', fail)
    request = nonstream._NonStreamRequest(agent, {})
    monkeypatch.setattr(request.clients, 'close_once', lambda *args: None)
    with pytest.raises(usage.AccountingFatal) as caught:
        request.run()
    assert caught.value is error and calls == [True]
    assert not request.thread.is_alive()


def sse(*, stop=True, omit=None):
    start = message(omit=omit)
    start['stop_reason'] = None
    start['usage']['output_tokens'] = 0
    events = [dict(type='message_start', message=start),
              dict(type='message_delta', delta=dict(stop_reason='end_turn', stop_sequence=None), usage=dict(output_tokens=4))]
    if stop:
        events.append(dict(type='message_stop'))
    return ''.join('event: ' + value['type'] + '\ndata: ' + json.dumps(value) + '\n\n' for value in events)


@pytest.mark.parametrize('mode', ['complete', 'missing_stop', 'missing_cache'])
def test_native_stream_wire_evidence_not_accumulated_defaults(two_stores, monkeypatch, mode):
    from agent import usage_anthropic as adapter, usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message, EmptyStreamError
    _, store, board = two_stores
    monkeypatch.setattr(adapter, '_transport_single_attempt', lambda value: True)
    def handler(request):
        assert journal.records(board)[-1]['action'] == 'begin_request'
        return httpx.Response(200, headers={'content-type': 'text/event-stream'},
            text=sse(stop=mode != 'missing_stop', omit='cache_creation_input_tokens' if mode == 'missing_cache' else None))
    with client_with_handler(handler) as client, usage.execution_scope(store, protocol=2):
        if mode == 'missing_stop':
            with pytest.raises(EmptyStreamError):
                create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]))
        else:
            create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]))
    records = journal.records(board)
    assert records[-1]['request_count'] == 1
    assert records[-1]['exact'] is (mode == 'complete')
    assert records[-1]['usage']['cache_read_tokens'] == 1000
    if mode == 'missing_stop':
        assert records[-2]['payload']['terminal'] is False
    if mode == 'missing_cache':
        assert 'cache_write_tokens' not in records[-1]['usage']


@pytest.mark.parametrize('asynchronous', [False, True])
@pytest.mark.parametrize('relay', [False, True])
@pytest.mark.asyncio
async def test_actual_auxiliary_wrapper_counts_native_before_normalization(two_stores, monkeypatch, asynchronous, relay):
    from agent import auxiliary_client as aux, usage_anthropic as adapter, usage_execution as usage
    _, store, board = two_stores
    monkeypatch.setattr(adapter, '_transport_single_attempt', lambda value: True)
    monkeypatch.setattr('agent.model_routing_managed.verify_managed_auxiliary', lambda *args: None)
    monkeypatch.setattr('agent.model_routing_auxiliary_guard.verify_adapter_request', lambda *args: None)
    monkeypatch.setattr(aux, '_relay_auxiliary_metadata', lambda **kwargs: ('fixture', 'fixture', {}) if relay else None)
    monkeypatch.setattr('agent.relay_llm.execute_current', lambda request, callback, **kwargs: callback(request))
    async def execute_async(request, callback, **kwargs):
        return await callback(request)
    monkeypatch.setattr('agent.relay_llm.execute_current_async', execute_async)
    monkeypatch.setattr('agent.auxiliary_hooks.run_with_aux_hooks', lambda callback, **kwargs: callback())
    async def async_hooks(callback, **kwargs):
        return await callback()
    monkeypatch.setattr('agent.auxiliary_hooks.arun_with_aux_hooks', async_hooks)
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=sse())
    with client_with_handler(handler) as client:
        wrapped = aux.AnthropicAuxiliaryClient(client, 'fixture', 'fixture', 'https://api.anthropic.com')
        with usage.execution_scope(store, protocol=2):
            if asynchronous:
                result = await aux._relay_async_completion(aux.AsyncAnthropicAuxiliaryClient(wrapped),
                    dict(model='fixture', max_tokens=10, messages=[]))
            else:
                result = aux._relay_sync_completion(wrapped, dict(model='fixture', max_tokens=10, messages=[]))
        assert result.choices[0].message.content == 'ok'
    records = journal.records(board)
    assert len(calls) == records[-1]['request_count'] == 1
    assert records[-1]['exact'] is True
    assert records[-1]['usage']['cache_read_tokens'] == 1000
    assert records[-1]['usage']['output_tokens'] == 4


@pytest.mark.parametrize('when', ['begin_request', 'observe_request'])
def test_native_persistence_failure_does_not_retry_or_fallback(two_stores, monkeypatch, when):
    from agent import usage_anthropic as adapter, usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message
    _, store, board = two_stores
    monkeypatch.setattr(adapter, '_transport_single_attempt', lambda value: True)
    real = store._apply
    calls = []
    def fail(operation, payload):
        if payload['action'] == when:
            raise OSError('fixture board write failure')
        return real(operation, payload)
    def handler(request):
        calls.append(True)
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=sse())
    with client_with_handler(handler) as client, usage.execution_scope(store, protocol=2):
        store._apply = fail
        try:
            with pytest.raises(usage.AccountingFatal, match='usage_persistence_failed'):
                create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]))
        finally:
            store._apply = real
    assert len(calls) == (0 if when == 'begin_request' else 1)
    assert not any(r['action'] == 'close_execution' for r in journal.records(board))


def test_stream_rejection_and_fallback_are_distinct_conserved_attempts(two_stores, monkeypatch):
    from agent import usage_anthropic as adapter, usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message
    _, store, board = two_stores
    monkeypatch.setattr(adapter, '_transport_single_attempt', lambda value: True)
    calls = []
    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if body.get('stream'):
            return httpx.Response(400, json={'error': {'type': 'invalid_request_error', 'message': 'stream not supported'}})
        return httpx.Response(200, json=message())
    with client_with_handler(handler) as client, usage.execution_scope(store, protocol=2):
        create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]))
    records = journal.records(board)
    assert len(calls) == records[-1]['request_count'] == 2
    assert records[-1]['exact'] is False
    assert records[-1]['requests'][0]['observation'] is None
    assert records[-1]['requests'][1]['observation']['payload']['complete'] is True


def test_outer_opaque_callback_is_not_added_again_as_native_usage(two_stores, monkeypatch):
    from agent import usage_anthropic as adapter, usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message
    _, store, board = two_stores
    monkeypatch.setattr(adapter, '_transport_single_attempt', lambda value: True)
    with client_with_handler(lambda request: httpx.Response(200, json=message())) as client:
        with usage.execution_scope(store, protocol=2):
            usage.physical_call(lambda request: create_anthropic_message(client, dict(request), prefer_stream=False),
                dict(model='fixture', max_tokens=10, messages=[]), adapter='custom/opaque')
    records = journal.records(board)
    assert records[-1]['request_count'] == 1 and records[-1]['exact'] is False
    assert records[-1]['usage']['cache_read_tokens'] == 1000
