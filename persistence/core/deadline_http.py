"""Bound interactive HTTP waits, including headers, bodies, DNS and proxy setup.

A stuck OS resolver cannot be killed. It retains one of the bounded attempt slots
and may not send credentials if it returns after its caller's deadline. Socket
shutdown terminates trickling readers; JSON decoding remains caller CPU work.
"""
from __future__ import annotations

import contextvars
import http.client
import io
import socket
import threading
import time
import urllib.error
import urllib.request
import urllib.response
from concurrent.futures import Future
from contextlib import suppress

_slots = threading.BoundedSemaphore(16)


class _Attempt:
    def __init__(self, timeout: float):
        self.deadline = time.monotonic() + timeout
        self.lock = threading.Lock()
        self.closed = False
        self.sockets = []

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if self.closed or remaining <= 0:
            raise TimeoutError('interactive storage deadline exceeded')
        return remaining

    def track(self, sock):
        with self.lock:
            if self.closed or time.monotonic() >= self.deadline:
                sock.close()
                raise TimeoutError('interactive storage deadline exceeded')
            self.sockets.append(sock)
        return sock

    def connect(self, address, timeout=None, source_address=None):
        # create_connection() resolves DNS before creating its socket, hiding
        # both the resolver delay and the connecting socket from cancellation.
        self.remaining()
        host, port = address
        addresses = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        error = None
        for family, kind, protocol, _, sockaddr in addresses:
            self.remaining()  # A late resolver must not initiate a connection.
            sock = None
            try:
                sock = self.track(socket.socket(family, kind, protocol))
                sock.settimeout(self.remaining())
                if source_address:
                    sock.bind(source_address)
                sock.connect(sockaddr)
                self.remaining()
                return sock
            except OSError as exc:
                error = exc
                if sock is not None:
                    sock.close()
        if error is not None:
            raise error
        raise OSError('getaddrinfo returns an empty list')

    def close(self):
        with self.lock:
            self.closed = True
            for sock in self.sockets:
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                sock.close()
            self.sockets.clear()


class _HTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, attempt, **kwargs):
        super().__init__(*args, **kwargs)
        self.attempt = attempt
        self._create_connection = attempt.connect

    def send(self, data):
        # In particular, recheck after DNS, proxy CONNECT and TLS handshake,
        # before the first request bytes (which may contain credentials).
        if self.sock is None:
            if not self.auto_open:
                raise http.client.NotConnected()
            self.connect()
        assert self.sock is not None
        self.sock.settimeout(self.attempt.remaining())
        return super().send(data)


class _HTTPSConnection(_HTTPConnection, http.client.HTTPSConnection):
    def connect(self):
        # Track raw sockets before proxy CONNECT and TLS sockets before handshake.
        http.client.HTTPConnection.connect(self)
        server_hostname = self._tunnel_host or self.host
        self.sock = self.attempt.track(self._context.wrap_socket(
            self.sock, server_hostname=server_hostname, do_handshake_on_connect=False))
        self.sock.settimeout(self.attempt.remaining())
        self.sock.do_handshake()


class _Handler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def __init__(self, attempt):
        super().__init__()
        self.attempt = attempt

    def http_open(self, request):
        return self.do_open(lambda *a, **kw: _HTTPConnection(*a, attempt=self.attempt, **kw), request)

    def https_open(self, request):
        return self.do_open(lambda *a, **kw: _HTTPSConnection(*a, attempt=self.attempt, **kw), request)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(request, attempt):
    opener = urllib.request.build_opener(_Handler(attempt), _NoRedirect())
    try:
        response = opener.open(request, timeout=attempt.remaining())
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        body = response.read()
        attempt.remaining()
        stream = io.BytesIO(body)
        if response.code >= 300:
            raise urllib.error.HTTPError(request.full_url, response.code, response.reason, response.headers, stream)
        return urllib.response.addinfourl(stream, response.headers, request.full_url, response.code)


def open_url(request, *, timeout: float):
    """Return a fully consumed response within timeout; no unbounded thread fanout."""
    if not _slots.acquire(blocking=False):
        raise TimeoutError('interactive storage request capacity reached')
    attempt, result = _Attempt(timeout), Future()
    context = contextvars.copy_context()

    def fetch():
        try:
            result.set_result(_fetch(request, attempt))
        except BaseException as exc:  # health: allow BLE001 -- Future transfers the unchanged error to its caller
            result.set_exception(exc)
        finally:
            _slots.release()

    worker = threading.Thread(target=lambda: context.run(fetch), name='interactive-storage-http', daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _slots.release()
        raise
    try:
        return result.result(timeout=attempt.remaining())
    finally:
        attempt.close()
