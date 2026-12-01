"""BB-1705: aiohttp accepting a peer-reset connection must not log an ERROR traceback.

On macOS, ``aiohttp.tcp_helpers.tcp_keepalive`` raises ``OSError(EINVAL)`` from
``RequestHandler.connection_made`` when the client reset the connection before a stalled loop
ran the callback; asyncio's default handler logged each as ERROR and bb_watch filed it as a
new error fingerprint. The gateway loop handler now logs it as one INFO line; any other EINVAL
(or any other callback) still reaches the default handler.
"""

from __future__ import annotations

import asyncio
import errno
import logging

import pytest

from gateway.run_loop_errors import is_accept_after_peer_reset
from gateway.run import _gateway_loop_exception_handler
from tests.waiting import async_wait_until


class _Handle:
    def __init__(self, text: str) -> None:
        self._text = text

    def __repr__(self) -> str:
        return self._text


def _context(exc: BaseException, handle: str = "<Handle RequestHandler.connection_made()>") -> dict:
    return {"message": "Exception in callback RequestHandler.connection_made()", "exception": exc,
            "handle": _Handle(handle)}


def test_classifier_matches_only_einval_from_connection_made():
    assert is_accept_after_peer_reset(_context(OSError(errno.EINVAL, "Invalid argument"))) is True
    assert is_accept_after_peer_reset(_context(OSError(errno.EBADF, "Bad file descriptor"))) is False
    assert is_accept_after_peer_reset(_context(RuntimeError("boom"))) is False
    other = {"message": "Exception in callback Foo.bar()", "exception": OSError(errno.EINVAL, "x"),
             "handle": _Handle("<Handle Foo.bar()>")}
    assert is_accept_after_peer_reset(other) is False


def test_handler_does_not_forward_peer_reset_einval_to_default(monkeypatch, caplog):
    loop = asyncio.new_event_loop()
    try:
        forwarded: list[dict] = []
        monkeypatch.setattr(loop, "default_exception_handler", forwarded.append)
        with caplog.at_level(logging.INFO, logger="gateway.run_loop_errors"):
            _gateway_loop_exception_handler(loop, _context(OSError(errno.EINVAL, "Invalid argument")))
        assert forwarded == []
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("already reset" in r.getMessage() for r in caplog.records)
    finally:
        loop.close()


def test_handler_still_forwards_other_einval(monkeypatch):
    loop = asyncio.new_event_loop()
    try:
        forwarded: list[dict] = []
        monkeypatch.setattr(loop, "default_exception_handler", forwarded.append)
        ctx = {"message": "Exception in callback Foo.bar()", "exception": OSError(errno.EINVAL, "x"),
               "handle": _Handle("<Handle Foo.bar()>")}
        _gateway_loop_exception_handler(loop, ctx)
        assert forwarded == [ctx]
    finally:
        loop.close()


def test_real_aiohttp_server_keepalive_einval_reaches_handler_and_is_quiet(monkeypatch):
    """Real aiohttp server and real loop; tcp_keepalive raises EINVAL as macOS does on a reset peer."""
    web = pytest.importorskip("aiohttp.web")
    from aiohttp import web_protocol

    def _einval(_transport):
        raise OSError(errno.EINVAL, "Invalid argument")

    monkeypatch.setattr(web_protocol, "tcp_keepalive", _einval)
    forwarded: list[dict] = []
    seen: list[dict] = []

    def _spy(loop, context):
        seen.append(context)
        _gateway_loop_exception_handler(loop, context)

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "default_exception_handler", forwarded.append)
        loop.set_exception_handler(_spy)
        app = web.Application()
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.close()
        await async_wait_until(lambda: bool(seen), timeout=5)
        await runner.cleanup()

    asyncio.run(_run())
    assert any(isinstance(c.get("exception"), OSError) for c in seen), "connection_made never raised"
    assert forwarded == [], [c.get("message") for c in forwarded]
