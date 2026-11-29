"""Owned sync offload: retain gateway tenure until its prefix children are joined."""
from __future__ import annotations

import asyncio
import contextlib


def _run(loop, keep_running):
    from hermes_cli.kanban_sync_apply_worker import isolated_apply
    with isolated_apply():
        loop(keep_running)


async def run_owned(loop, keep_running, stopped):
    """Cancellation requests cooperative stop, then waits before lease release.

    Cancelling asyncio.to_thread alone abandons a live writer thread. Shield its
    task, latch the same tenure's stop flag, and absorb nested cancels until all
    its child processes and SQLite handles have actually closed.
    """
    worker = asyncio.create_task(asyncio.to_thread(_run, loop, keep_running))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        stopped.set()
        while not worker.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({worker})
        if not worker.cancelled():
            worker.exception()  # retrieve any terminal fault while preserving cancellation
        raise
