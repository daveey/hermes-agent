"""Loopback OTLP HTTP with an absolute exchange deadline."""
from __future__ import annotations

import http.client
import socket
import threading
import time
from urllib.parse import urlsplit


def post(endpoint: str, payload: bytes, *, timeout: float = 2.0) -> None:
    target = urlsplit(endpoint)
    if target.scheme != 'http' or target.hostname != '127.0.0.1' or target.username or target.query or target.fragment:
        raise ValueError('OTLP requires private loopback HTTP')
    deadline = time.monotonic() + timeout
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
    timer = None
    try:
        conn.connect()
        sock = conn.sock
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('OTLP exchange deadline')

        def expire():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(remaining, expire)
        timer.daemon = True
        timer.start()
        conn.request('POST', target.path, payload, {'Content-Type': 'application/x-protobuf'})
        response = conn.getresponse()
        response.read(1024)
        if time.monotonic() >= deadline:
            raise TimeoutError('OTLP exchange deadline')
        if not 200 <= response.status < 300:
            raise OSError('OTLP collector rejected export')
    finally:
        if timer is not None:
            timer.cancel()
        conn.close()
