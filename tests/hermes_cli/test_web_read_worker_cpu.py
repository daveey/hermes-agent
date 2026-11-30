"""Worker identity/CPU observations through the real coalesced runner."""
import asyncio
import json
import threading

import pytest

from hermes_cli import web_read_stages as reads
from hermes_cli import web_request_stages as stages
from hermes_cli.web_read_coalescing import coalesced_read
from tests.hermes_cli.test_web_read_stages import Sink
from tests.waiting import async_wait_until


@pytest.mark.asyncio
@pytest.mark.parametrize('fail', [False, True])
async def test_worker_scope_cpu_followers_and_cancelled_caller(monkeypatch, fail):
    sink = Sink()
    entered, release = threading.Event(), threading.Event()
    observed = []
    samples = iter([101, 202, 303, 404])
    monkeypatch.setattr(reads, 'thread_cpu_ns', lambda: next(samples))

    def function(secret):
        observed.append((threading.get_native_id(), stages._request_trace.get()))
        with reads.read_phase('live_build'):
            entered.set()
            assert release.wait(5)
        if fail:
            raise ValueError(secret)
        return {'private': secret}

    wrapped = coalesced_read(function)

    async def call(rid):
        token = stages._request_trace.set((sink, {'id': rid}))
        try:
            return await wrapped('PRIVATE_PAYLOAD')
        finally:
            stages._request_trace.reset(token)

    leader = asyncio.create_task(call('a' * 32))
    follower = None
    try:
        await async_wait_until(entered.is_set, timeout=3, what='worker entered')
        follower = asyncio.create_task(call('b' * 32))
        await async_wait_until(lambda: len([r for r in sink.rows if r['stage'] == 'read_join']) == 2,
                               timeout=3, what='follower joined')
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
        assert not any(r['stage'] == 'read_worker_end' for r in sink.rows)
        release.set()
        if fail:
            with pytest.raises(ValueError, match='PRIVATE_PAYLOAD'):
                await follower
        else:
            assert await follower == {'private': 'PRIVATE_PAYLOAD'}
    finally:
        release.set()
        await asyncio.gather(*[t for t in (leader, follower) if t], return_exceptions=True)
    joins = [r for r in sink.rows if r['stage'] == 'read_join']
    assert [r['id'] for r in joins] == ['a' * 32, 'b' * 32]
    assert len({r['read_id'] for r in sink.rows}) == 1
    worker = [r for r in sink.rows if 'thread_cpu_ns' in r]
    assert [r['stage'] for r in worker] == ['read_worker_start', 'read_phase_start',
                                          'read_phase_end', 'read_worker_end']
    assert [r['thread_cpu_ns'] for r in worker] == [101, 202, 303, 404]
    assert {r['native_tid'] for r in worker} == {observed[0][0]}
    assert observed[0][1][1]['id'] == 'a' * 32  # actual anyio propagation, not assumed
    assert all(r['id'] == 'a' * 32 for r in worker)
    assert 'PRIVATE' not in json.dumps(sink.rows)


@pytest.mark.asyncio
async def test_nested_phase_exception_ends_spans_in_real_worker(monkeypatch):
    sink = Sink()
    samples = iter([101, 202, 303, 404, 505, 606])
    monkeypatch.setattr(reads, 'thread_cpu_ns', lambda: next(samples))
    observed_tids = []

    def function():
        observed_tids.append(threading.get_native_id())
        with reads.read_phase('live_rows'):
            with reads.read_phase('live_build'):
                raise RuntimeError('PRIVATE_PHASE_ERROR')

    token = stages._request_trace.set((sink, {'id': 'a' * 32}))
    try:
        with pytest.raises(RuntimeError, match='PRIVATE_PHASE_ERROR'):
            await coalesced_read(function)()
    finally:
        stages._request_trace.reset(token)
    worker = [r for r in sink.rows if 'thread_cpu_ns' in r]
    assert [(r['stage'], r.get('phase')) for r in worker] == [
        ('read_worker_start', None),
        ('read_phase_start', 'live_rows'),
        ('read_phase_start', 'live_build'),
        ('read_phase_end', 'live_build'),
        ('read_phase_end', 'live_rows'),
        ('read_worker_end', None),
    ]
    assert [r['thread_cpu_ns'] for r in worker] == [101, 202, 303, 404, 505, 606]
    assert {r['native_tid'] for r in worker} == {observed_tids[0]}
    assert len({r['read_id'] for r in sink.rows}) == 1
    assert all(r['id'] == 'a' * 32 for r in sink.rows)
    assert 'PRIVATE' not in json.dumps(sink.rows)


@pytest.mark.asyncio
@pytest.mark.parametrize('fail', [False, True])
async def test_worker_restores_scope_in_noncopying_runner(fail):
    # This controlled runner intentionally does not copy ContextVars; unlike
    # anyio's real worker context, its caller can observe a missing reset.
    sink = Sink()
    outer = reads.ReadTrace()
    outer_token = reads._read_trace.set(outer)
    request_token = stages._request_trace.set((sink, {'id': 'a' * 32}))
    trace = reads.ReadTrace()

    async def runner(function):
        return function()

    def function():
        assert reads._read_trace.get() is trace
        if fail:
            raise RuntimeError('controlled error')
        return 7

    try:
        if fail:
            with pytest.raises(RuntimeError, match='controlled error'):
                await trace.run(runner, function)
        else:
            assert await trace.run(runner, function) == 7
        assert reads._read_trace.get() is outer
    finally:
        stages._request_trace.reset(request_token)
        reads._read_trace.reset(outer_token)


@pytest.mark.asyncio
async def test_disabled_path_does_not_sample_or_retain_scope(monkeypatch):
    def forbidden():
        pytest.fail('disabled trace sampled CPU')
    monkeypatch.setattr(reads, 'thread_cpu_ns', forbidden)
    def function():
        with reads.read_phase('live_build'):
            assert reads._read_trace.get() is None
        return 7
    assert await coalesced_read(function)() == 7


@pytest.mark.asyncio
async def test_phase_privacy_and_cardinality(monkeypatch):
    sink = Sink()
    monkeypatch.setattr(reads, 'thread_cpu_ns', lambda: 123)
    def function():
        for _ in range(100):
            for phase in reads.READ_PHASES:
                with reads.read_phase(phase):
                    pass
        with pytest.raises(ValueError):
            with reads.read_phase('PRIVATE_QUERY'):
                pass
    token = stages._request_trace.set((sink, {'id': 'a' * 32}))
    try:
        await coalesced_read(function)()
    finally:
        stages._request_trace.reset(token)
    phases = [r for r in sink.rows if r['stage'].startswith('read_phase_')]
    assert len(phases) == 2 * len(reads.READ_PHASES)
    assert {r['phase'] for r in phases} == reads.READ_PHASES
    assert all(set(r) == {'stage', 'mono_ns', 'id', 'read_id', 'phase', 'native_tid', 'thread_cpu_ns'}
               for r in phases)
    assert 'PRIVATE' not in json.dumps(sink.rows)


@pytest.mark.asyncio
async def test_refresh_acquisition_error_and_invalid_scope_are_bounded():
    sink = Sink()
    class Refused:
        def __enter__(self):
            raise RuntimeError('PRIVATE_LOCK_ERROR')
        def __exit__(self, *exc):
            pytest.fail('unacquired lock released')
    def function():
        with pytest.raises(ValueError, match='unknown refresh scope'):
            with reads.read_refresh(Refused(), 'PRIVATE_SCOPE'):
                pytest.fail('invalid scope entered')
        with reads.read_refresh(Refused()):
            pytest.fail('unacquired body entered')
    token = stages._request_trace.set((sink, {'id': 'a' * 32}))
    try:
        with pytest.raises(RuntimeError, match='PRIVATE_LOCK_ERROR'):
            await coalesced_read(function)()
    finally:
        stages._request_trace.reset(token)
    phases = [r for r in sink.rows if 'phase' in r]
    assert [(r['stage'], r['phase']) for r in phases] == [
        ('read_phase_start', 'live_refresh_wait'), ('read_phase_end', 'live_refresh_wait')]
    assert 'PRIVATE' not in json.dumps(sink.rows)
