"""Annotation worker custody under repeated lifespan cancellation."""
import asyncio
from types import SimpleNamespace
import threading

import pytest

from hermes_cli import fact_annotation_boot, fact_annotation_lifespan


@pytest.mark.platforms('linux')
@pytest.mark.parametrize('prepare_failure,close_failure', [(False, False), (True, False), (False, True)])
def test_cancelled_prepare_and_close_keep_worker_custody(monkeypatch, prepare_failure, close_failure):
    monkeypatch.setenv('HERMES_FACTS_ANNOTATION', '1')
    entered, release = threading.Event(), threading.Event()
    closing, close_release = threading.Event(), threading.Event()
    events = []
    app = SimpleNamespace(state=SimpleNamespace())
    class Runtime:
        def close(self):
            events.append('close_begin')
            closing.set()
            if not close_release.wait(5): raise RuntimeError('fixture close timeout')
            if close_failure: raise ValueError('close_failure')
            events.append('closed')
    runtime = Runtime()
    def prepare(*, on_created):
        entered.set()
        if not release.wait(5): raise RuntimeError('fixture prepare timeout')
        on_created(runtime)
        events.append('created')
        if prepare_failure: raise ValueError('prepare_failure')
    monkeypatch.setattr(fact_annotation_boot, 'prepare', prepare)
    async def run():
        async def owner():
            async with fact_annotation_lifespan.lifespan(app):
                events.append('body')
        task = asyncio.create_task(owner())
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            # Queue a barrier behind the owner's cancellation delivery, not a
            # wall-time negative assertion or an assumed executor schedule.
            barrier = asyncio.Event()
            asyncio.get_running_loop().call_soon(barrier.set)
            await barrier.wait()
            assert not task.done()
            task.cancel()
            release.set()
            assert await asyncio.to_thread(closing.wait, 2)
            task.cancel()
            barrier.clear()
            asyncio.get_running_loop().call_soon(barrier.set)
            await barrier.wait()
            assert not task.done()
            assert app.state.annotation_facts is runtime
            task.cancel()
            close_release.set()
            with pytest.raises(asyncio.CancelledError) as error:
                await task
            assert app.state.annotation_facts is (runtime if close_failure else None)
            if close_failure:
                assert isinstance(error.value.__cause__, ValueError)
                assert str(error.value.__cause__) == 'close_failure'
            assert events.count('created') == 1
            assert events.count('close_begin') == 1
            assert events.count('closed') == (0 if close_failure else 1)
            assert 'body' not in events
        finally:
            release.set()
            close_release.set()
            try:
                await task
            except (asyncio.CancelledError, ValueError):
                pass
    asyncio.run(run())
