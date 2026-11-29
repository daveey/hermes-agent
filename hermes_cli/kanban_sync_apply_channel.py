"""Private socketpair framing for a gateway's trusted local apply child.

No listener, pickle decoding or caller-selected executable. Every byte transfer
has a deadline and checks the owner's cooperative stop between bounded waits.
"""
from __future__ import annotations

import json
import socket
import struct
import time


class Channel:
    def __init__(self, sock, *, timeout=180.0, checkpoint=lambda: None):
        self.socket = sock
        self.socket.settimeout(0.1)
        self.timeout = timeout
        self.checkpoint = checkpoint

    def _transfer(self, data, *, receive=False):
        deadline = time.monotonic() + self.timeout
        offset = 0
        chunks = []
        count = data if receive else len(data)
        while offset < count:
            self.checkpoint()
            if time.monotonic() >= deadline:
                raise TimeoutError('apply child channel deadline exceeded')
            try:
                chunk = self.socket.recv(min(count-offset, 65536)) if receive else self.socket.send(data[offset:offset+65536])
            except TimeoutError:
                continue
            if not chunk:
                raise EOFError('apply child channel closed')
            if receive:
                chunks.append(chunk)
                offset += len(chunk)
            else:
                offset += chunk
        return b''.join(chunks)

    def send(self, message):
        raw = json.dumps(message, allow_nan=False, separators=(',', ':')).encode()
        self._transfer(struct.pack('!Q', len(raw)) + raw)

    def recv(self):
        size, = struct.unpack('!Q', self._transfer(8, receive=True))
        return json.loads(self._transfer(size, receive=True))

    def close(self):
        self.socket.close()
