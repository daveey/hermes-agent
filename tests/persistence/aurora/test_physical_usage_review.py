"""Regression coverage for the independent physical accounting review."""
import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from persistence.conversation.usage import BillingRoute, UsageDelta
from tests.persistence.aurora import test_physical_materialization_usage as helpers

opened = helpers.opened


@pytest.mark.parametrize('marker,expected', [(None, 4), ('_delegate_from', 4), ('_tool_call_from', 4), ('_copied_from', 4), ('_branched_from', 1)])
def test_auxiliary_accounting_branch_not_transcript_boundary(opened, marker, expected):
    store, wire = opened
    parent = helpers.source('parent')
    child = wire.value['sessions'][0]
    parent['record']['source_row_order'] = helpers.cell(2)
    child['record']['parent_session_id'] = helpers.cell('parent')
    child['record']['model_config'] = helpers.cell(json.dumps({marker: 'parent'}) if marker else None)
    wire.value['sessions'].append(parent)
    a, b = helpers.ledger_entry(1, task='compression', calls=3), helpers.ledger_entry(2, task='compression', calls=1)
    a['record']['session_id'] = helpers.cell('parent')
    wire.value['session_model_usage'] = [a, b]
    assert store.usage.auxiliary_usage_by_task('canonical-session')['compression'].api_call_count == expected


@pytest.mark.parametrize('reader', ['recent_route', 'prompt_cache_clock'])
def test_public_and_aio_read_barrier_without_loop_blocking(opened, monkeypatch, reader):
    store, wire = opened
    accepted, release, reading = threading.Event(), threading.Event(), threading.Event()
    original = store.usage._apply_delta
    def held(*args):
        accepted.set()
        assert release.wait(5)
        original(*args)
        wire.value['session_model_usage'] = [helpers.ledger_entry(1, model='committed')]
    monkeypatch.setattr(store.usage, '_apply_delta', held)
    # Clock projection itself is covered separately; isolate the ordering here.
    if reader == 'prompt_cache_clock':
        from persistence.aurora.coordination_cp import transcript_reads
        class Cut:
            def __init__(self, *args):
                self.sessions = {'canonical-session': dict(prompt_cache_clock='committed' if release.is_set() else None,
                    cache_read_tokens=0, cache_write_tokens=0)}
                self.rows = []
        monkeypatch.setattr(transcript_reads, 'TranscriptCut', Cut)
    def read():
        reading.set()
        return getattr(store.usage, reader)('canonical-session')
    with ThreadPoolExecutor(3) as pool:
        writer = pool.submit(store.usage.queue_usage, 'canonical-session', UsageDelta(route=BillingRoute(model='m')))
        try:
            assert accepted.wait(5)
            assert store.usage.flush_usage(0) is False
            async def loop_read():
                return getattr(store.usage, reader)('canonical-session')
            # This loop-thread read must return stale data immediately.
            assert asyncio.run(loop_read()) is None or reader == 'prompt_cache_clock'
            observer = pool.submit(read)
            assert reading.wait(5)
            assert not observer.done()
            release.set()
            writer.result(5)
            value = observer.result(5)
            assert value.route.model == 'committed' if reader == 'recent_route' else value.clock == 'committed'
            async def aio_read():
                return await getattr(store.aio.usage, reader)('canonical-session')
            value = asyncio.run(aio_read())
            assert value.route.model == 'committed' if reader == 'recent_route' else value.clock == 'committed'
        finally:
            release.set()


def test_cache_readers_use_one_owned_original_cut(opened, monkeypatch):
    store, wire = opened
    from persistence.aurora.coordination_cp import transcript_reads
    calls = []
    class Cut:
        def __init__(self, ctx, sid):
            calls.append((ctx.coordination_owner, sid))
            self.sessions = {'canonical-session': dict(prompt_cache_clock='review-clock', cache_read_tokens=1, cache_write_tokens=0)}
            self.rows = [dict(session_id='canonical-session', role='assistant', active=1, compacted=0, timestamp=11.),
                         dict(session_id='canonical-session', role='assistant', active=1, compacted=0, timestamp=10.),
                         dict(session_id='canonical-session', role='assistant', active=0, compacted=1, timestamp=99.),
                         dict(session_id='foreign', role='assistant', active=0, compacted=1, timestamp=100.)]
    monkeypatch.setattr(transcript_reads, 'TranscriptCut', Cut)
    assert store.usage.prompt_cache_generation('canonical-session') == 1
    clock = store.usage.prompt_cache_clock('canonical-session')
    assert (clock.clock, clock.last_assistant_at, clock.generation) == ('review-clock', 11., 1)
    assert store.usage.prompt_cache_generation('unknown') == 0
    assert store.usage.prompt_cache_clock('unknown') is None
    assert len(calls) == 4 and wire.calls == []
