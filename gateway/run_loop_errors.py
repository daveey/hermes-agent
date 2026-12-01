"""Gateway serving-loop exception handler (moved from ``gateway/run.py``) and its noise classifiers.

BB-1705, the aiohttp peer-reset case:

aiohttp's ``RequestHandler.connection_made`` enables SO_KEEPALIVE through
``aiohttp.tcp_helpers.tcp_keepalive`` without guarding ``OSError`` (aiohttp 3.14.5; its
``tcp_nodelay`` sibling does suppress it). On macOS ``setsockopt`` returns EINVAL once the
peer has reset the connection, so when the gateway loop stalls past a client's deadline
(Desktop's 5 s ticket bootstrap) every connection the client abandoned meanwhile raises
from ``connection_made`` the moment the loop catches up, and asyncio's default handler logs
each one as an ERROR traceback. The connection is already dead and the transport's reader
tears it down, so this is a symptom of the stall, not a server fault: it is logged as one
INFO line instead. Gated on the exact callback AND errno so any other EINVAL still surfaces.
"""

from __future__ import annotations

import asyncio
import errno
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

_CALLBACK = "RequestHandler.connection_made"


def is_accept_after_peer_reset(context: dict[str, Any]) -> bool:
    """True for the EINVAL ``RequestHandler.connection_made`` raises on a peer-reset socket."""
    exc = context.get("exception")
    if not isinstance(exc, OSError) or exc.errno != errno.EINVAL:
        return False
    return _CALLBACK in repr(context.get("handle")) or _CALLBACK in str(context.get("message") or "")


_TRANSIENT_NETWORK_ERROR_CLASS_NAMES = frozenset({
    "TimedOut", "NetworkError", "ReadError", "WriteError", "ConnectError", "ConnectTimeout",
    "ReadTimeout", "WriteTimeout", "PoolTimeout", "RemoteProtocolError", "ServerDisconnectedError",
    "ClientConnectorError", "ClientOSError"})


def _is_transient_network_error(exc: BaseException) -> bool:
    """True for transient network errors safe to log + swallow (the next poll recovers; never crash).

    Walks the cause chain so wrapped errors (PTB ``NetworkError`` over ``httpx.ConnectError``) match.

    The crash class targeted by #31066 / #31110: an unhandled Telegram ``TimedOut`` (or peer
    ``NetworkError`` / ``httpx`` connection error) propagating to the event loop and killing the entire
    gateway process. These are by definition transient — the next poll cycle or user action recovers — so
    they must never crash the process.
    """
    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    depth = 0
    while cur is not None and depth < 12:
        ident = id(cur)
        if ident in seen:
            break
        seen.add(ident)
        depth += 1
        if type(cur).__name__ in _TRANSIENT_NETWORK_ERROR_CLASS_NAMES:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _gateway_loop_exception_handler(
    loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    """Loop-level safety net for transient network errors (installed once by ``start_gateway``).

    Logs WARNING with traceback; non-transient errors go to the default handler so real bugs surface.

    Catches the ``telegram.error.TimedOut`` crash class (issues #31066 / #31110) and any peer transient
    network error before it can kill the gateway process.
    """
    exc = context.get("exception")
    if is_accept_after_peer_reset(context):  # BB-1705: macOS keepalive EINVAL on a peer-reset socket
        logger.info("aiohttp accepted a connection the peer had already reset (loop stall?): %s", exc)
        return
    if exc is not None and _is_transient_network_error(exc):
        task = context.get("future") or context.get("task")
        task_name = ""
        if task is not None:
            try:
                task_name = task.get_name() if hasattr(task, "get_name") else repr(task)
            except Exception:
                task_name = repr(task)
        logger.warning(
            "Gateway swallowed transient network error from %s: %s: %s", task_name or "<unknown task>",
            type(exc).__name__, exc, exc_info=(type(exc), exc, exc.__traceback__))
        return
    loop.default_exception_handler(context)
