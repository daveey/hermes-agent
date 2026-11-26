"""Negative native-adapter proof boundaries and unmanaged outcome compatibility."""
import contextvars
import json
from types import SimpleNamespace

import httpx
import pytest

from tests.agent import test_usage_anthropic as native
from tests.gateway import test_worker_usage_receipts as receipts
from tests.hermes_cli import test_kanban_usage_journal as journal

running = receipts.running
two_stores = receipts.two_stores


@pytest.mark.parametrize('shape', ['null_start', 'null_delta', 'no_delta', 'decreasing'])
def test_raw_stream_defaults_or_nonterminal_usage_are_not_exact(two_stores, monkeypatch, shape):
    from agent import usage_anthropic as adapter, usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message
    _, store, board = two_stores
    monkeypatch.setattr(adapter, '_transport_single_attempt', lambda value: True)
    start = native.message()
    start['stop_reason'] = None
    start['usage']['output_tokens'] = 10 if shape == 'decreasing' else 0
    delta_usage = dict(output_tokens=4)
    if shape == 'null_start':
        start['usage'] = None
        # Missing input must not become synthetic input=0 from normalizer.
        delta_usage.update(cache_read_input_tokens=1000, cache_creation_input_tokens=0)
    if shape == 'null_delta':
        delta_usage = None
    events = [dict(type='message_start', message=start)]
    if shape != 'no_delta':
        events.append(dict(type='message_delta', delta=dict(stop_reason='end_turn', stop_sequence=None), usage=delta_usage))
    events.append(dict(type='message_stop'))
    body = ''.join('event: ' + e['type'] + '\ndata: ' + json.dumps(e) + '\n\n' for e in events)
    with native.client_with_handler(lambda request: httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=body)) as client:
        with usage.execution_scope(store, protocol=2):
            create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]))
    assert journal.records(board)[-1]['exact'] is False
    if shape == 'null_start':
        assert 'input_tokens' not in journal.records(board)[-1]['usage']


@pytest.mark.parametrize('managed', [False, True])
def test_unknown_http_internals_do_not_break_or_certify_calls(two_stores, monkeypatch, managed):
    from agent import usage_anthropic as adapter, usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message
    _, store, board = two_stores
    def unsupported(client):
        raise AttributeError('fixture SDK shape changed')
    monkeypatch.setattr(adapter, '_transport_single_attempt', unsupported)
    with native.client_with_handler(lambda request: httpx.Response(200, json=native.message())) as client:
        if managed:
            with usage.execution_scope(store, protocol=2):
                assert create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]), prefer_stream=False)
            assert journal.records(board)[-1]['exact'] is False
        else:
            assert create_anthropic_message(client, dict(model='fixture', max_tokens=10, messages=[]), prefer_stream=False)
            assert journal.records(board) == []


@pytest.mark.parametrize('async_call', [False, True])
@pytest.mark.asyncio
async def test_bypassed_owned_seam_cannot_certify_empty_set(two_stores, async_call):
    from agent import usage_execution as usage
    _, store, board = two_stores
    async def unmetered(request):
        return object()
    with usage.execution_scope(store, protocol=2):
        with pytest.raises(usage.AccountingFatal, match='usage_owned_dispatch_unmetered'):
            if async_call:
                await usage.owned_dispatch_async(unmetered, {})
            else:
                usage.owned_dispatch(lambda request: object(), {})
    assert not any(r['action'] == 'close_execution' for r in journal.records(board))


def test_native_nested_context_cannot_spend_after_execution_closed(two_stores):
    from agent import usage_execution as usage
    from agent.anthropic_adapter import create_anthropic_message
    _, store, _board = two_stores
    saved = []
    calls = []
    with native.client_with_handler(lambda request: calls.append(True) or httpx.Response(200, json=native.message())) as client:
        with usage.execution_scope(store, protocol=2):
            usage.physical_call(lambda request: saved.append(contextvars.copy_context()) or SimpleNamespace(usage={}), {}, adapter='opaque')
        with pytest.raises(usage.AccountingFatal, match='usage_execution_unavailable'):
            saved[0].run(create_anthropic_message, client, dict(model='fixture', max_tokens=10, messages=[]), prefer_stream=False)
    assert calls == []


@pytest.mark.parametrize('async_call', [False, True])
@pytest.mark.asyncio
async def test_owned_aux_wrapper_preserves_classified_provider_outcome(async_call):
    from agent import auxiliary_client as aux
    original = ValueError('fixture provider original')
    classified = aux._ClassifiedAttempt(SimpleNamespace(error=original))
    judged = []
    def fail(request):
        raise classified
    async def afail(request):
        raise classified
    with pytest.raises(ValueError) as caught:
        if async_call:
            await aux._provider_callback_async(afail, judged, owned=True)({})
        else:
            aux._provider_callback(fail, judged, owned=True)({})
    assert caught.value is original and judged == [classified]


@pytest.mark.parametrize('kind', ['ordinary', 'sdk_default', 'shared', 'subclass', 'retrying', 'hooked', 'custom_mount'])
def test_actual_transport_eligibility_refuses_hidden_paths(kind):
    import anthropic
    from agent import usage_anthropic as adapter
    from agent.process_bootstrap import _shared_transport_cls
    class CustomClient(httpx.Client):
        pass
    client = None
    if kind == 'sdk_default':
        sdk = anthropic.Anthropic(api_key='fixture')
    else:
        transport = httpx.HTTPTransport(retries=1 if kind == 'retrying' else 0)
        if kind == 'shared':
            transport = _shared_transport_cls()(transport)
        kwargs = dict(transport=transport, trust_env=False)
        if kind == 'hooked':
            kwargs['event_hooks'] = {'response': [lambda response: None]}
        if kind == 'custom_mount':
            kwargs['mounts'] = {'https://': httpx.MockTransport(lambda request: httpx.Response(200))}
        client = (CustomClient if kind == 'subclass' else httpx.Client)(**kwargs)
        sdk = anthropic.Anthropic(api_key='fixture', http_client=client)
    try:
        assert adapter._eligible(sdk) is (kind in {'ordinary', 'sdk_default', 'shared'})
    finally:
        sdk.close()
        if kind == 'shared':
            transport._inner.close()
