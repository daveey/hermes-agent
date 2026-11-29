"""Join an annotation startup/shutdown worker despite caller cancellation.

Not a timeout or a kill mechanism. A hung worker holds its owner's shutdown;
claim no quiescence until it actually returns. Run only on a running event loop
with the returned task kept private, not independently cancelled by another owner.
"""
import asyncio


async def joined_to_thread(operation, /, *args, after_success=None, **kwargs):
    """Defer caller cancellation until the worker and success callback finish.

    Shield each await, including repeated cancellation during cleanup. Retrieve
    worker exceptions exactly once. When cancellation and worker failure coincide,
    cancellation propagates with the worker failure as its explicit cause. Without
    cancellation, the original worker exception propagates unchanged. A synchronous
    after_success callback runs on the event-loop thread only on actual success,
    before cancellation is re-raised (e.g. clear custody only after close returned).
    This deliberately does NOT cancel the asyncio wrapper/executor worker.
    """
    worker = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    cancellation = None
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError as exc:
            cancellation = exc
        except BaseException:  # health: allow BLE001 -- retrieve and rethrow exact worker error below, preserving pending cancellation and custody
            # Worker is complete; retrieve its exact error below. No abandonment.
            break
    try:
        result = worker.result()
    except BaseException as error:
        if cancellation is not None:
            raise cancellation from error
        raise
    if after_success is not None:
        after_success()
    if cancellation is not None:
        raise cancellation
    return result
