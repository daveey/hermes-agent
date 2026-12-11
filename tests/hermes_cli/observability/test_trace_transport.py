import asyncio
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from hermes_cli.observability.request_tracing import TraceMiddleware
from hermes_cli.observability.trace_transport import post


@pytest.mark.parametrize('reply', [b'HTTP/1.1 200 OK\r\nX: ', b'HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n'])
def test_absolute_deadline_interrupts_drip_headers_and_body(reply):
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    stopped = threading.Event()

    def serve():
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(reply)
            while not stopped.wait(.02):
                try:
                    conn.sendall(b'x')
                except OSError:
                    break

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    start = time.monotonic()
    try:
        with pytest.raises((OSError, ValueError)):
            post(f'http://127.0.0.1:{listener.getsockname()[1]}/insert/opentelemetry/v1/traces', b'x', timeout=.2)
        assert time.monotonic() - start < 1
    finally:
        stopped.set()
        listener.close()
        worker.join(2)
    assert not worker.is_alive()


def test_non_ascii_traceparent_is_not_repaired():
    captures = []

    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 500})
        await send({'type': 'http.response.body', 'body': b''})

    async def send(message):
        pass

    middleware = TraceMiddleware(app, exporter=SimpleNamespace(submit=captures.append))
    asyncio.run(middleware({'type': 'http', 'method': 'GET', 'path': '/api/sessions',
                            'headers': [(b'traceparent', b'00-' + b'a'*32 + b'-' + b'b'*16 + b'-01\xff')]}, None, send))
    assert captures[0][0]['traceId'] != 'a'*32
    assert 'parentSpanId' not in captures[0][0]
