"""Real loopback coverage for the interactive storage wall-clock deadline."""
from __future__ import annotations

import contextvars
import http.server
import socket
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from persistence.core import deadline_http


@pytest.mark.parametrize("path", ["/stall-headers", "/trickle", "/trickle-chunked"])
def test_real_resume_transport_outage_is_bounded(monkeypatch, loopback, path):
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.aurora._transport import AuroraTransport
    from persistence.core.read_budget import read_budget
    from tui_gateway import server

    base_url, state = loopback.url, loopback
    transport = AuroraTransport(ControlPlaneClient(base_url, token="test-token", timeout=15))
    monkeypatch.setattr(server, "_profile_home", lambda *_: None)

    def open_store(*_):
        transport.request("GET", path)
        pytest.fail("stalled peer unexpectedly completed")

    monkeypatch.setattr(server, "_profile_session_db", open_store)
    started = time.monotonic()
    with read_budget(0.2):
        response = server.handle_request({"id": "resume", "method": "session.resume",
                                          "params": {"session_id": "stored", "eager_build": True}})
    assert time.monotonic() - started < 1
    assert state.received.is_set()
    assert response["error"]["data"]["code"] == "storage_unavailable"
    assert response["error"]["data"]["transient"] is True


def test_retries_share_one_operation_deadline(monkeypatch, loopback):
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.aurora._transport import AuroraTransport
    from persistence.core.errors import StoreUnavailable
    from persistence.core.read_budget import read_budget

    base_url, state = loopback.url, loopback
    transport = AuroraTransport(ControlPlaneClient(base_url, token="test-token", timeout=15))
    started = time.monotonic()
    with read_budget(0.3), pytest.raises(StoreUnavailable):
        transport.request("GET", "/error")
    assert time.monotonic() - started < 0.7
    assert len(state.requests) == 2
    assert transport._client.timeout == 15


@pytest.fixture(autouse=True)
def isolated_slots(monkeypatch):
    """Keep tests independent and assert that no helper worker is stranded."""
    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(deadline_http, "_slots", slots)
    original_workers = set(threading.enumerate())
    yield slots
    for thread in set(threading.enumerate()) - original_workers:
        if thread.name == "interactive-storage-http":
            thread.join(timeout=2)
            assert not thread.is_alive(), "HTTP attempt leaked a worker"
    # The original semaphore's public API verifies both permits were returned.
    assert slots.acquire(blocking=False), "first attempt slot leaked"
    assert slots.acquire(blocking=False), "second attempt slot leaked"
    assert not slots.acquire(blocking=False)
    slots.release()
    slots.release()


@pytest.fixture
def loopback(monkeypatch):
    # Exercise only the real loopback server, regardless of machine proxy env.
    monkeypatch.setattr(urllib.request, "getproxies", dict)
    state = SimpleNamespace(
        stop=threading.Event(), received=threading.Event(), disconnected=threading.Event(),
        requests=[], bytes_sent=0,
    )

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            state.requests.append((self.path, dict(self.headers)))
            state.received.set()
            if self.path == "/stall-headers":
                # No status line: a deadline must interrupt getresponse().
                self.connection.settimeout(2)
                try:
                    if self.connection.recv(1) == b"":
                        state.disconnected.set()
                except OSError:
                    pass
                return
            if self.path in ("/trickle", "/trickle-chunked"):
                self.send_response(200)
                if self.path.endswith("chunked"):
                    self.send_header("Transfer-Encoding", "chunked")
                    chunk = b"1\r\nx\r\n"
                else:
                    self.send_header("Content-Length", "10000")
                    chunk = b"x"
                self.end_headers()
                try:
                    while not state.stop.is_set():
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        state.bytes_sent += 1
                        # Each byte arrives well inside the socket timeout, but
                        # the entire body would take much longer than the budget.
                        if state.stop.wait(0.015):
                            break
                except OSError:
                    state.disconnected.set()
                return
            status = 503 if self.path == "/error" else 200
            body = b'{"error":"temporarily unavailable"}' if status == 503 else b'{"ok":true}'
            if self.path == "/redirect":
                status = 302
                body = b"do not forward credentials"
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Loopback", "yes")
            if status == 302:
                self.send_header("Location", "/success")
            self.end_headers()
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except OSError:
                pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    worker.start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    state.port = server.server_port
    try:
        yield state
    finally:
        state.stop.set()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
        assert not worker.is_alive()


def _request(loopback, path="/success"):
    return urllib.request.Request(loopback.url + path, headers={"Authorization": "Bearer test-only"})


def test_success_returns_detached_body_and_headers(loopback):
    with deadline_http.open_url(_request(loopback), timeout=1) as response:
        assert response.code == 200
        assert response.headers["X-Loopback"] == "yes"
        assert response.geturl() == loopback.url + "/success"
        assert response.read() == b'{"ok":true}'
    assert loopback.requests[0][1]["Authorization"] == "Bearer test-only"


def test_http_error_preserves_body_and_headers(loopback):
    with pytest.raises(urllib.error.HTTPError) as caught:
        deadline_http.open_url(_request(loopback, "/error"), timeout=1)
    with caught.value as error:
        assert error.code == 503
        assert error.reason == "Service Unavailable"
        assert error.headers["X-Loopback"] == "yes"
        assert error.read() == b'{"error":"temporarily unavailable"}'


def test_redirect_is_not_followed(loopback):
    with pytest.raises(urllib.error.HTTPError) as caught:
        deadline_http.open_url(_request(loopback, "/redirect"), timeout=1)
    with caught.value as error:
        assert error.code == 302
        assert error.read() == b"do not forward credentials"
    assert [path for path, _ in loopback.requests] == ["/redirect"]


def test_stalled_headers_have_wall_deadline_and_close_socket(loopback):
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        deadline_http.open_url(_request(loopback, "/stall-headers"), timeout=0.2)
    elapsed = time.monotonic() - started
    assert loopback.received.is_set(), "must exercise response headers, not DNS"
    assert 0.15 <= elapsed < 0.8
    assert loopback.disconnected.wait(1), "deadline must shut down the peer socket"


@pytest.mark.parametrize("path", ["/trickle", "/trickle-chunked"])
def test_trickling_body_cannot_extend_wall_deadline(loopback, path):
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        deadline_http.open_url(_request(loopback, path), timeout=0.2)
    elapsed = time.monotonic() - started
    assert loopback.bytes_sent >= 3, "must actually receive trickling bytes"
    assert 0.15 <= elapsed < 0.8
    assert loopback.disconnected.wait(1), "deadline must terminate trickling reader"


def test_stuck_dns_keeps_slots_bounded_and_never_sends_late_credentials(loopback, monkeypatch):
    real_getaddrinfo = socket.getaddrinfo
    release_dns = threading.Event()
    entered = []
    workers = []
    lock = threading.Lock()

    def blocked_dns(*args, **kwargs):
        with lock:
            entered.append(args)
            workers.append(threading.current_thread())
        assert release_dns.wait(3), "test failed to release fake OS resolver"
        return real_getaddrinfo(*args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", blocked_dns)
    try:
        for _ in range(2):
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                deadline_http.open_url(_request(loopback), timeout=0.1)
            assert time.monotonic() - started < 0.7
        assert len(entered) == 2
        assert all(worker.is_alive() for worker in workers)
        for _ in range(8):
            started = time.monotonic()
            with pytest.raises(TimeoutError, match="capacity"):
                deadline_http.open_url(_request(loopback), timeout=1)
            assert time.monotonic() - started < 0.2
        assert len(entered) == 2, "capacity rejection must not start DNS workers"
        assert not loopback.received.is_set()
    finally:
        release_dns.set()
        for worker in workers:
            worker.join(timeout=2)
            assert not worker.is_alive()
    assert not loopback.received.is_set(), "expired DNS results must not send credentials"
    # Both slots are usable again once the resolvers have really returned.
    with deadline_http.open_url(_request(loopback), timeout=1) as response:
        assert response.read() == b'{"ok":true}'
    assert len(loopback.requests) == 1


def test_dns_must_recheck_deadline_even_before_caller_cancellation(loopback, monkeypatch):
    real_getaddrinfo = socket.getaddrinfo
    attempt = deadline_http._Attempt(1)

    def expired_dns(*args, **kwargs):
        result = real_getaddrinfo(*args, **kwargs)
        # Model the resolver returning after the deadline while the caller has
        # not yet been scheduled to run attempt.close(). No timing race needed.
        attempt.deadline = time.monotonic() - 1
        return result

    monkeypatch.setattr(socket, "getaddrinfo", expired_dns)
    try:
        with pytest.raises((TimeoutError, urllib.error.URLError)):
            deadline_http._fetch(_request(loopback), attempt)
        assert not loopback.received.is_set(), "late DNS result sent Authorization"
    finally:
        attempt.close()


def test_request_send_rechecks_deadline_after_connect(loopback, monkeypatch):
    real_connect = deadline_http._Attempt.connect
    attempt = deadline_http._Attempt(1)

    def expired_connect(self, *args, **kwargs):
        sock = real_connect(self, *args, **kwargs)
        # Model the worker being descheduled after connect but before send.
        self.deadline = time.monotonic() - 1
        return sock

    monkeypatch.setattr(deadline_http._Attempt, "connect", expired_connect)
    try:
        with pytest.raises((TimeoutError, urllib.error.URLError)):
            deadline_http._fetch(_request(loopback), attempt)
        assert not loopback.received.is_set(), "expired connection sent Authorization"
    finally:
        attempt.close()


def test_connecting_socket_is_registered_for_cancellation(loopback, monkeypatch):
    real_connect = socket.socket.connect
    attempt = deadline_http._Attempt(1)
    seen = []

    def checked_connect(sock, address):
        assert sock in attempt.sockets, "in-flight connect socket must be cancellable"
        seen.append(sock)
        return real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", checked_connect)
    try:
        with deadline_http._fetch(_request(loopback), attempt) as response:
            assert response.read() == b'{"ok":true}'
        assert len(seen) == 1
    finally:
        attempt.close()


def test_stalled_tls_handshake_has_wall_deadline(monkeypatch):
    monkeypatch.setattr(urllib.request, "getproxies", dict)
    received = threading.Event()
    disconnected = threading.Event()
    data = bytearray()
    errors = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(2)

    def stall_tls():
        try:
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                while chunk := peer.recv(4096):
                    data.extend(chunk)
                    received.set()
                disconnected.set()
        except OSError as exc:
            errors.append(exc)

    worker = threading.Thread(target=stall_tls, daemon=True)
    worker.start()
    try:
        request = urllib.request.Request(
            f"https://127.0.0.1:{listener.getsockname()[1]}/success",
            headers={"Authorization": "Bearer test-only"},
        )
        started = time.monotonic()
        with pytest.raises((TimeoutError, urllib.error.URLError)) as caught:
            deadline_http.open_url(request, timeout=0.2)
        if isinstance(caught.value, urllib.error.URLError):
            assert isinstance(caught.value.reason, TimeoutError)
        assert 0.15 <= time.monotonic() - started < 0.8
        assert received.wait(1), "must actually start the TLS handshake"
        assert disconnected.wait(1), "deadline must shut down the TLS socket"
        assert b"Bearer test-only" not in data
        assert not errors
    finally:
        listener.close()
        worker.join(timeout=3)
        assert not worker.is_alive()


def test_worker_preserves_contextvars(loopback, monkeypatch):
    value = contextvars.ContextVar("deadline_http_test_context", default="missing")
    real_getaddrinfo = socket.getaddrinfo
    seen = []

    def resolving(*args, **kwargs):
        seen.append(value.get())
        return real_getaddrinfo(*args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolving)
    token = value.set("caller-context")
    try:
        with deadline_http.open_url(_request(loopback), timeout=1) as response:
            assert response.read() == b'{"ok":true}'
    finally:
        value.reset(token)
    assert seen == ["caller-context"]


def test_thread_start_failure_returns_slot(loopback, monkeypatch):
    def fail_start(self):
        raise RuntimeError("cannot start worker")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_start)
        with pytest.raises(RuntimeError, match="cannot start worker"):
            deadline_http.open_url(_request(loopback), timeout=1)
    with deadline_http.open_url(_request(loopback), timeout=1) as response:
        assert response.read() == b'{"ok":true}'
