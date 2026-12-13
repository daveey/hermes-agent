import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from hermes_cli.observability.request_tracing import CURRENT, Exporter, RequestTrace, TraceMiddleware, traceparent, selected


def test_traceparent_and_sampling():
    state = RequestTrace('a'*32, '')
    token = CURRENT.set(state)
    try:
        assert traceparent() == f'00-{state.trace_id}-{state.span_id}-01'
        assert selected(1.01, 200, '1'*32)
        assert selected(.01, 500, '1'*32)
        assert not selected(1., 200, '1'*32)
    finally:
        CURRENT.reset(token)
    assert traceparent() is None
    assert sum(selected(.01, 200, f'{value:032x}') for value in range(10000)) == 100


@pytest.mark.asyncio
async def test_backend_sync_thread_keeps_traceparent_for_cp(monkeypatch):
    from hermes_cli.control_plane import _BaseAuroraClient
    captures, requests = [], []
    class Client(_BaseAuroraClient):
        base_url = 'http://127.0.0.1:1'
        def _worker_provenance_headers(self):
            return {}
    def opened(req, **kwargs):
        requests.append(req)
        return SimpleNamespace()
    monkeypatch.setattr('urllib.request.urlopen', opened)
    app = FastAPI()
    app.add_middleware(TraceMiddleware, exporter=SimpleNamespace(submit=captures.append))
    @app.get('/api/sessions/{sid}')
    def route(sid: str):
        Client()._open('GET', '/v1/cards')
        from fastapi.responses import JSONResponse
        return JSONResponse({'ok': True}, status_code=500)
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        await client.get('/api/sessions/SECRET?key=SECRET', headers={'traceparent': '00-'+'a'*32+'-'+'b'*16+'-00'})
    assert captures[0][0]['parentSpanId'] == 'b'*16
    assert 'SECRET' not in json.dumps(captures)
    assert requests[0].get_header('Traceparent') == '00-'+'a'*32+'-'+captures[0][0]['spanId']+'-01'
    assert CURRENT.get() is None

def test_export_is_explicit_opt_in_and_loopback_only():
    from hermes_cli.observability.request_trace_lifecycle import configured_exporter

    assert configured_exporter({}).endpoint == ""
    assert Exporter().endpoint == ""
    assert configured_exporter({"dashboard": {"request_tracing": {"enabled": "true"}}}).endpoint == ""
    assert configured_exporter({"dashboard": {"request_tracing": {"enabled": True}}}).endpoint.startswith("http://127.0.0.1:")
    for endpoint in ("https://example.com/insert/opentelemetry/v1/traces", "http://localhost/insert/opentelemetry/v1/traces", "http://user:pass@127.0.0.1/insert/opentelemetry/v1/traces", "http://127.0.0.1/insert/opentelemetry/v1/traces?q=secret"):
        with pytest.raises(ValueError):
            configured_exporter({"dashboard": {"request_tracing": {"enabled": True, "endpoint": endpoint}}})


@pytest.mark.asyncio
async def test_lifespan_fresh_exporter_and_closed_admission(monkeypatch):
    from hermes_cli.observability.request_trace_lifecycle import request_trace_lifespan

    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"dashboard": {"request_tracing": {"enabled": True}}})
    app = FastAPI()
    async with request_trace_lifespan(app):
        first = app.state.request_trace_exporter
        assert first.endpoint and not first.closed and first.thread is None
    assert first.closed
    first.submit([])
    assert first.queue.empty()
    async with request_trace_lifespan(app):
        assert app.state.request_trace_exporter is not first
        assert not app.state.request_trace_exporter.closed


@pytest.mark.asyncio
async def test_plugin_template_and_unknown_method_do_not_leak():
    captures = []
    app = FastAPI()
    app.add_middleware(TraceMiddleware, exporter=SimpleNamespace(submit=captures.append))
    @app.get("/api/plugins/PRIVATE/{secret}")
    def route(secret: str):
        from fastapi.responses import JSONResponse
        return JSONResponse({}, status_code=503)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.get("/api/plugins/PRIVATE/SECRET?token=HIDDEN")
    assert captures[0][0]["name"] == "GET /api/plugins/{other}"
    assert not any(value in json.dumps(captures) for value in ("PRIVATE", "SECRET", "HIDDEN"))


def test_exporter_real_loopback_failure_never_blocks_caller():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    received = threading.Event()
    release = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.set()
            release.wait(5)
            self.send_response(503)
            self.end_headers()
        def log_message(self, format, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    exporter = Exporter(endpoint=f"http://127.0.0.1:{server.server_port}/insert/opentelemetry/v1/traces", capacity=1)
    from hermes_cli.observability.request_tracing import span
    payload = [span("a"*32,"b"*16,"","GET /api/sessions",1,2)]
    try:
        exporter.submit(payload)
        assert received.wait(5)
        # The collector has not replied; submit and close must still return.
        exporter.submit(payload)
        exporter.submit(payload)
        assert exporter.dropped == 1
        exporter.close()
        release.set()
        thread = exporter.thread
        assert thread is not None
        thread.join(5)
        assert not exporter.thread or not exporter.thread.is_alive()
        assert exporter.errors >= 1
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def test_exporter_truncated_chunk_then_success_and_dead_worker_recovery():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from tests.waiting import wait_until
    from hermes_cli.observability.request_tracing import span

    class Handler(BaseHTTPRequestHandler):
        calls = 0

        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            type(self).calls += 1
            self.send_response(200)
            if self.calls == 1:
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                self.wfile.write(b'5\r\nab')
                self.close_connection = True
            else:
                self.send_header('Content-Length', '0')
                self.end_headers()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    exporter = Exporter(endpoint=f'http://127.0.0.1:{server.server_port}/insert/opentelemetry/v1/traces')
    payload = [span('a'*32, 'b'*16, '', 'GET /api/sessions', 1, 2)]
    try:
        # A retained dead Thread must not wedge admission forever either.
        exporter.thread = threading.Thread(target=lambda: None)
        exporter.thread.start()
        exporter.thread.join(5)
        exporter.submit(payload)
        wait_until(lambda: exporter.errors == 1, timeout=5)
        assert exporter.errors == 1
        exporter.submit(payload)
        wait_until(lambda: exporter.exported == 1, timeout=5)
        assert exporter.exported == 1
        assert exporter.queue.unfinished_tasks == 0
    finally:
        exporter.close()
        thread = exporter.thread
        if thread is not None:
            thread.join(5)
        worker.join(0)
        server.shutdown()
        server.server_close()
        worker.join(5)


@pytest.mark.asyncio
async def test_stream_is_selected_at_final_body_not_response_headers(monkeypatch):
    import hermes_cli.observability.request_tracing as tracing

    clock = [100.0]
    captures = []
    # RequestTrace's default_factory captures perf_counter at class definition.
    monkeypatch.setattr(tracing, 'RequestTrace', lambda *args: RequestTrace(*args, start_clock=clock[0]))
    monkeypatch.setattr(tracing.time, 'perf_counter', lambda: clock[0])

    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'first', 'more_body': True})
        assert captures == []
        clock[0] += 2
        await send({'type': 'http.response.body', 'body': b'last', 'more_body': False})
        assert len(captures) == 1

    async def send(message):
        pass

    middleware = TraceMiddleware(app, exporter=SimpleNamespace(submit=captures.append))
    await middleware({'type': 'http', 'method': 'GET', 'path': '/api/sessions',
                      'headers': [(b'traceparent', b'00-11111111111111111111111111111111-bbbbbbbbbbbbbbbb-00')]}, None, send)
    assert len(captures) == 1
    assert CURRENT.get() is None
