"""Physical transcript publication must outlive its two bounded CP lock waits."""
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermes_cli.control_plane import ControlPlaneClient
from persistence.aurora._transport import AuroraTransport

PATH = '/v1/coordination/runtime/transcript/edit/replace'


@pytest.mark.parametrize('method,path,explicit,expected', [
    ('POST', PATH, None, 75.),
    ('post', PATH, None, 75.),
    ('GET', PATH, None, 15.),
    ('POST', PATH+'-other', None, 15.),
    ('POST', '/v1/coordination/runtime/transcript/edit/read', None, 15.),
    ('POST', '/v1/leases/claim', None, 15.),
    ('POST', PATH, .2, .2),
    ('POST', PATH, 90., 90.),
])
def test_publication_budget_is_exact_and_preserves_explicit_timeout(monkeypatch, method, path, explicit, expected):
    observed = []

    def open_request(req, *, timeout):
        observed.append((req.method, req.full_url, timeout))
        return io.BytesIO(b'{}')

    monkeypatch.setattr('urllib.request.urlopen', open_request)
    kwargs = {} if explicit is None else {'timeout': explicit}
    client = ControlPlaneClient('http://127.0.0.1:1', token='fixture', **kwargs)
    assert client.request(method, path, body={}) == {}
    assert observed == [(method.upper(), 'http://127.0.0.1:1'+path, expected)]


def test_actual_publication_socket_can_wait_past_old_fifteen_second_budget():
    requests = []
    reached = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            requests.append(self.path)
            self.rfile.read(int(self.headers['Content-Length']))
            reached.set()
            # Real socket read, not a mocked timeout/response. Shorter than either
            # CP's 25s writer wait or this route's 75s response budget.
            threading.Event().wait(16)  # health: allow HX013 -- delayed ACK beyond old 15s socket deadline is the tested behavior
            raw = json.dumps({'revisions': {'authority': 2}}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except BrokenPipeError:
                pass  # expected when replaying the old client's 15s deadline

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        transport = AuroraTransport(base_url=f'http://127.0.0.1:{server.server_port}')
        assert transport.request('POST', PATH, body={'fixture': True}) == {'revisions': {'authority': 2}}
        assert reached.is_set()
        assert requests == [PATH]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_unknown_publication_is_never_replayed(monkeypatch):
    calls = []

    def lost_ack(req, *, timeout):
        calls.append((req.full_url, timeout))
        raise TimeoutError('committed response was lost')

    monkeypatch.setattr('urllib.request.urlopen', lost_ack)
    transport = AuroraTransport(base_url='http://127.0.0.1:1')
    from persistence.core.errors import StoreUnavailable
    with pytest.raises(StoreUnavailable):
        transport.request('POST', PATH, body={})
    assert calls == [('http://127.0.0.1:1'+PATH, 75.)]
