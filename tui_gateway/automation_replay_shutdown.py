"""Bounded planned-stop barrier for the existing automation replay journal."""
from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)
HANDOFF_TIMEOUT_S = 2.0


async def handoff_for_shutdown(timeout: float = HANDOFF_TIMEOUT_S) -> bool:
    """Retire before yielding; wait for even an already-publishing handoff.

    Retirement also transfers deliveries scheduled by workers still draining. This
    barrier is repeated after their drain, before session stores close. Failure is
    reported, never interpreted as durable custody; hard kills remain unrecoverable.
    """
    from hermes_cli.host_loop_lease import retire_host_loops
    from tui_gateway import automation_replay as replay

    retire_host_loops("gateway-stop", "gateway is stopping")
    try:
        async with asyncio.timeout(max(0.0, timeout)):
            while True:
                with replay._lock:
                    pending = bool(replay._entries)
                if not pending:
                    return True
                await asyncio.to_thread(replay.handoff_all)
                # Another retirement thread can still own an in-flight publish.
                # The count returned by handoff_all is not a completion barrier.
                with replay._lock:
                    pending = bool(replay._entries)
                if not pending:
                    return True
                await asyncio.sleep(0.02)
    except TimeoutError:
        logger.warning("automation-replay: shutdown handoff incomplete; local custody remains at exit")
        return False
