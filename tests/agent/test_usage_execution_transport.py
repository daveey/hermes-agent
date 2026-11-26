"""Adopted store through physical callbacks; no live provider or sealed-run claim. [daveey]"""
import contextvars
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from tests.gateway import test_worker_usage_receipts as receipt_tests
from tests.hermes_cli import test_kanban_usage_journal as journal_tests

running = receipt_tests.running
two_stores = receipt_tests.two_stores


def test_physical_callback_journals_before_call_and_raw_before_discard(two_stores):
    from agent import usage_execution as usage
    _, store, board = two_stores
    raw = SimpleNamespace(usage={'input_tokens': 20, 'cache_read_tokens': 1000})
    def transport(request):
        records = journal_tests.records(board)
        assert [r['action'] for r in records] == ['begin_execution', 'begin_request']
        return raw
    with usage.execution_scope(store, protocol=2):
        assert usage.physical_call(transport, {}, adapter='fixture/opaque') is raw
    records = journal_tests.records(board)
    assert records[2]['payload'] == dict(action='observe_request', request_ordinal=1,
        usage={'cache_read_tokens': 1000}, terminal=True, complete=False)
    assert records[-1]['request_count'] == 1 and records[-1]['exact'] is False


def test_copied_thread_and_nested_callback_have_one_identity(two_stores):
    from agent import usage_execution as usage
    _, store, board = two_stores
    def inner(request):
        return SimpleNamespace(usage={'output_tokens': 7})
    def outer(request):
        context = contextvars.copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(context.run, usage.physical_call, inner, request, adapter='nested').result()
    with usage.execution_scope(store, protocol=2):
        usage.physical_call(outer, {}, adapter='fixture/outer')
        context = contextvars.copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(context.run, usage.physical_call, inner, {}, adapter='fixture/thread').result()
    records = journal_tests.records(board)
    assert len([r for r in records if r['action'] == 'begin_request']) == 2
    assert records[-1]['usage'] == {'output_tokens': 14}


def test_uncopied_thread_is_not_unmanaged_fallback(two_stores):
    from agent import usage_execution as usage
    _, store, _ = two_stores
    called = []
    with usage.execution_scope(store, protocol=2), ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(usage.AccountingFatal, match='usage_context_missing'):
            pool.submit(usage.physical_call, lambda request: called.append(request), {}, adapter='fixture').result()
    assert called == []


@pytest.mark.parametrize('when', ['begin_request', 'observe_request'])
def test_persistence_failure_is_fatal_not_provider_retry(two_stores, when):
    from agent import usage_execution as usage
    _, store, board = two_stores
    real = store._apply
    calls = []
    def fail(operation, payload):
        if payload['action'] == when:
            raise OSError('fixture accounting disk refusal')
        return real(operation, payload)
    with usage.execution_scope(store, protocol=2):
        store._apply = fail
        try:
            with pytest.raises(usage.AccountingFatal, match='usage_persistence_failed'):
                # Mirrors retry/fallback's Exception boundary: a fatal cannot start a second callback.
                try:
                    usage.physical_call(lambda request: calls.append(request) or SimpleNamespace(usage={}), {}, adapter='fixture')
                except Exception:
                    calls.append('wrong-retry')
        finally:
            store._apply = real
    assert len(calls) == (0 if when == 'begin_request' else 1)
    records = journal_tests.records(board)
    assert not any(r['action'] == 'close_execution' for r in records)


def test_unknown_protocol_or_ack_refuses_before_callback(two_stores):
    from agent import usage_execution as usage
    _, store, board = two_stores
    with pytest.raises(usage.AccountingFatal, match='usage_protocol_required'):
        with usage.execution_scope(store, protocol=1):
            pytest.fail('old protocol admitted')
    assert journal_tests.records(board) == []
    real = store._apply
    store._apply = lambda *args: {'protocol': 1}
    try:
        with pytest.raises(usage.AccountingFatal, match='usage_protocol_ack_required'):
            with usage.execution_scope(store, protocol=2):
                pytest.fail('old owner admitted')
    finally:
        store._apply = real


@pytest.mark.asyncio
async def test_async_callback_commits_through_off_loop_store(two_stores):
    from agent import usage_execution as usage
    _, store, board = two_stores
    async def transport(request):
        assert journal_tests.records(board)[-1]['action'] == 'begin_request'
        return SimpleNamespace(usage={'cache_read_tokens': 99})
    with usage.execution_scope(store, protocol=2):
        await usage.physical_call_async(transport, {}, adapter='fixture/async')
    assert journal_tests.records(board)[-1]['usage'] == {'cache_read_tokens': 99}


def test_stream_records_terminal_native_usage_not_finalizer_dict(two_stores):
    from agent import usage_execution as usage
    _, store, board = two_stores
    def create(request):
        assert journal_tests.records(board)[-1]['action'] == 'begin_request'
        return iter([SimpleNamespace(usage=None), SimpleNamespace(usage={'output_tokens': 4})])
    with usage.execution_scope(store, protocol=2):
        assert len(list(usage.physical_stream(create, {}, adapter='fixture/stream'))) == 2
    records = journal_tests.records(board)
    assert records[-2]['payload']['usage'] == {'output_tokens': 4}
    assert records[-1]['exact'] is False


def test_abandoned_stream_keeps_gap_and_fences_late_callback(two_stores):
    from agent import usage_execution as usage
    _, store, board = two_stores
    with usage.execution_scope(store, protocol=2):
        stream = usage.physical_stream(lambda request: iter([SimpleNamespace(usage={'output_tokens': 4})]), {}, adapter='fixture')
        next(stream)
        stream.close()
    records = journal_tests.records(board)
    assert records[-1]['exact'] is False
    observed = records[-1]['requests'][0]['observation']['payload']
    assert observed['usage'] == {'output_tokens': 4}
    assert observed['terminal'] is False and observed['complete'] is False


def test_unscoped_ordinary_calls_are_unchanged():
    from agent import usage_execution as usage
    value = object()
    assert usage.physical_call(lambda request: value, {}, adapter='fixture') is value
    assert usage.physical_stream(lambda request: value, {}, adapter='fixture') is value


def test_distinct_nested_requests_are_not_suppressed(two_stores):
    from agent import usage_execution as usage
    _, store, board = two_stores
    def outer(request):
        usage.physical_call(lambda child: SimpleNamespace(usage={'output_tokens': 3}), {'different': True}, adapter='child')
        return SimpleNamespace(usage={'output_tokens': 5})
    with usage.execution_scope(store, protocol=2):
        usage.physical_call(outer, {}, adapter='outer')
    assert journal_tests.records(board)[-1]['request_count'] == 2
    assert journal_tests.records(board)[-1]['usage'] == {'output_tokens': 8}


def test_stream_delayed_until_after_root_close_never_calls_provider(two_stores):
    from agent import usage_execution as usage
    _, store, board = two_stores
    called = []
    with usage.execution_scope(store, protocol=2):
        stream = usage.physical_stream(lambda request: called.append(True) or iter([]), {}, adapter='fixture')
    with pytest.raises(usage.AccountingFatal, match='usage_execution_unavailable'):
        next(stream)
    assert called == []
    assert journal_tests.records(board)[-1]['exact'] is False


def test_open_stream_withholds_execution_closure(two_stores):
    from agent import usage_execution as usage
    _, store, board = two_stores
    stream = None
    try:
        with pytest.raises(usage.AccountingFatal, match='usage_callbacks_still_active'):
            with usage.execution_scope(store, protocol=2):
                stream = usage.physical_stream(lambda request: iter([SimpleNamespace(usage={'output_tokens': 4})]), {}, adapter='fixture')
                next(stream)
        assert not any(r['action'] == 'close_execution' for r in journal_tests.records(board))
    finally:
        if stream is not None:
            with pytest.raises(usage.AccountingFatal, match='usage_execution_unavailable'):
                stream.close()


def test_copied_context_cannot_resume_after_root_close(two_stores):
    from agent import usage_execution as usage
    _, store, _ = two_stores
    called = []
    with usage.execution_scope(store, protocol=2):
        context = contextvars.copy_context()
    with pytest.raises(usage.AccountingFatal, match='usage_execution_unavailable'):
        context.run(usage.physical_call, lambda request: called.append(True), {}, adapter='fixture')
    assert called == []


def test_native_sdk_fields_preserve_only_explicit_disjoint_counters():
    from anthropic.types import Usage
    from agent.usage_execution import _known
    raw = Usage(input_tokens=20, output_tokens=4, cache_read_input_tokens=1000)
    assert _known(SimpleNamespace(usage=raw)) == {
        'input_tokens': 20, 'output_tokens': 4, 'cache_read_tokens': 1000}
    # The native SDK defaults absent cache creation; that is not evidenced zero.
    assert 'cache_write_tokens' not in _known(SimpleNamespace(usage=raw))
    assert _known({'usage': {'input_tokens': 1020, 'output_tokens': 4}}) == {'output_tokens': 4}


def test_stream_accumulates_distinct_fields_and_max_within_one_request(two_stores):
    from agent import usage_execution as usage
    _, store, board = two_stores
    chunks = [SimpleNamespace(usage={'output_tokens': 7}), SimpleNamespace(usage={'output_tokens': 3, 'cache_read_tokens': 1000})]
    with usage.execution_scope(store, protocol=2):
        list(usage.physical_stream(lambda request: iter(chunks), {}, adapter='opaque/stream'))
    records = journal_tests.records(board)
    assert len([r for r in records if r['action'] == 'observe_request']) == 1
    assert records[-1]['usage'] == {'output_tokens': 7, 'cache_read_tokens': 1000}
    assert records[-1]['exact'] is False
