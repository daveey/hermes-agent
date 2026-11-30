"""Exact legacy board path observations preserve refresh custody and payload."""
import asyncio
import threading


import pytest

from hermes_cli import web_read_stages as reads
from hermes_cli import web_request_stages as stages
from plugins.kanban.dashboard import board_rows
from tests.hermes_cli.test_web_read_stages import Sink
from tests.plugins import test_kanban_board_incremental as helpers
from tests.plugins import test_kanban_board_shadow as shadow_helpers
from tests.waiting import async_wait_until

board = helpers.board
shadow_board = shadow_helpers.shadow_board


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [False, True])
async def test_incremental_emits_wait_while_blocked_and_held_until_release(board, failure):
    helpers._seed()
    helpers._read(board)
    path = str(board.kanban_db.kanban_db_path())
    obs = board_rows._observer(path)
    sink = Sink()
    inside, release = threading.Event(), threading.Event()
    real_lock = obs.refresh
    real_lock.acquire()

    class Lock:
        def __enter__(self):
            return real_lock.__enter__()
        def __exit__(self, *exc):
            assert not any(r.get('phase') == 'live_refresh_held' and r['stage'] == 'read_phase_end'
                           for r in sink.rows)
            return real_lock.__exit__(*exc)
    obs.refresh = Lock()

    def build(conn, prev, changed):
        inside.set()
        assert release.wait(5)
        if failure:
            raise ValueError('PRIVATE_BUILD_ERROR')
        return {'cards': []}
    def run():
        return board_rows.incremental((path, 'diagnostic-test'), path, build, lambda: pytest.fail('fallback'))
    from hermes_cli.web_read_coalescing import coalesced_read
    token = stages._request_trace.set((sink, {'id': 'c' * 32}))
    task = asyncio.create_task(coalesced_read(run)())
    stages._request_trace.reset(token)
    try:
        await async_wait_until(lambda: any(r.get('phase') == 'live_refresh_wait' for r in sink.rows),
                               timeout=3, what='blocked acquisition start')
        assert not inside.is_set()
        assert [(r['stage'], r['phase']) for r in sink.rows if 'phase' in r] == [
            ('read_phase_start', 'live_refresh_wait')]
        real_lock.release()
        await async_wait_until(inside.is_set, timeout=3, what='held build')
        assert [(r['stage'], r['phase']) for r in sink.rows if 'phase' in r] == [
            ('read_phase_start', 'live_refresh_wait'), ('read_phase_end', 'live_refresh_wait'),
            ('read_phase_start', 'live_refresh_held')]
        assert real_lock.locked()
        release.set()
        if failure:
            with pytest.raises(ValueError, match='PRIVATE_BUILD_ERROR'):
                await task
        else:
            assert await task == {'cards': []}
        assert not real_lock.locked()
        assert [r for r in sink.rows if 'phase' in r][-1]['stage'] == 'read_phase_end'
        assert [r for r in sink.rows if 'phase' in r][-1]['phase'] == 'live_refresh_held'
    finally:
        if not inside.is_set() and real_lock.locked():
            real_lock.release()
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        obs.refresh = real_lock


@pytest.mark.asyncio
async def test_full_fixed_clock_board_equal_with_and_without_trace(board, monkeypatch):
    helpers._seed()
    from plugins.kanban.dashboard import board_read
    monkeypatch.setattr(board_read.time, 'time', lambda: 1800000000)
    board_rows.clear()
    expected = helpers._read(board)
    board_rows.clear()
    sink = Sink()
    token = stages._request_trace.set((sink, {'id': 'd' * 32}))
    from hermes_cli.web_read_coalescing import coalesced_read
    try:
        actual = await coalesced_read(lambda: helpers._read(board))()
    finally:
        stages._request_trace.reset(token)
    assert actual == expected  # full JSON, no dynamic-field stripping
    assert {r['phase'] for r in sink.rows if 'phase' in r} >= {
        'live_rows', 'live_build', 'live_project', 'shadow', 'live_refresh_wait', 'live_refresh_held'}
    assert len([r for r in sink.rows if 'phase' in r]) <= 2 * len(reads.READ_PHASES)


@pytest.mark.asyncio
@pytest.mark.parametrize('fallback', [False, True])
async def test_shadow_and_fallback_full_payload_parity(shadow_board, monkeypatch, fallback):
    from plugins.kanban.dashboard import board_read
    from hermes_cli.web_read_coalescing import coalesced_read
    monkeypatch.setattr(board_read.time, 'time', lambda: 1800000000)
    if fallback:
        monkeypatch.setattr(board_rows, '_observer', lambda path: None)
    expected = shadow_helpers._read(shadow_board)
    board_rows.clear()
    sink = Sink()
    token = stages._request_trace.set((sink, {'id': 'e' * 32}))
    try:
        actual = await coalesced_read(lambda: shadow_helpers._read(shadow_board))()
    finally:
        stages._request_trace.reset(token)
    assert actual == expected
    phases = {r['phase'] for r in sink.rows if 'phase' in r}
    assert {'live_rows', 'live_build', 'live_project', 'shadow', 'shadow_build', 'shadow_project'} <= phases
    assert ('shadow_refresh_wait' in phases) is not fallback
    assert ('shadow_refresh_held' in phases) is not fallback
    assert ('live_refresh_wait' in phases) is not fallback
    assert len([r for r in sink.rows if 'phase' in r]) == 2 * len(phases)
    assert len(phases) <= len(reads.READ_PHASES)
