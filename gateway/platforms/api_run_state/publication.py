"""Ordered off-loop status writes with retained uncertain-outcome barriers."""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import copy
import threading

from persistence.core.errors import StoreUnavailable


class StatusPublication:
    """One adapter's submission order, including synchronous worker callbacks.

    The caller holds ``lock`` while replacing local state and submitting its
    detached snapshot. No transport work or wait runs under that lock. A failed
    publication poisons later writes for that run: an unknown ACK must not be
    compensated or replayed by a newer snapshot. Other runs remain independent.
    """

    def __init__(self):
        self.lock = threading.RLock()
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix='hermes-api-status')
        self._tails = {}
        self._closed = False

    def submit(self, store, run_id, status):
        with self.lock:
            if self._closed:
                raise StoreUnavailable('Run status publication is closed')
            previous = self._tails.get(run_id)
            snapshot = copy.deepcopy(status)
            context = contextvars.copy_context()

            def publish():
                if previous is not None:
                    previous.result()  # A failed/unknown publication fences this run.
                store.update_status(run_id, snapshot)

            self._tails[run_id] = self._executor.submit(context.run, publish)

    def barrier(self, run_id):
        with self.lock:
            return self._tails.get(run_id)

    async def flush(self, run_id):
        await self.wait(self.barrier(run_id))

    @staticmethod
    async def wait(future):
        if future is not None:
            # Request cancellation must not cancel an accepted durable write.
            await asyncio.shield(asyncio.wrap_future(future))

    def retire(self, run_id):
        """Forget only acknowledged tails; pending/unknown results remain barriers."""
        with self.lock:
            future = self._tails.get(run_id)
            if future is not None and future.done() and not future.cancelled() and future.exception() is None:
                del self._tails[run_id]
                return True
            return future is None

    def close(self):
        """Fence new submissions, then drain accepted writes before closing storage.

        Invoked off-loop. Futures remain retained, including failed ones, so later
        status polls cannot mistake local state for acknowledged publication.
        """
        with self.lock:
            self._closed = True
        self._executor.shutdown(wait=True)
