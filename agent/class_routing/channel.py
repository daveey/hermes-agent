"""Bounded inherited-channel client/protocol for native vetter invocations only.

No environment discovery, credential access, network dial or fallback. The
supervisor binds the other endpoint to exactly one attempt and owns its lifetime.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
import socket
import struct
import time

from agent.class_routing.policy import ModelRoutingError
from agent.class_routing.wire import VETTER_CHANNEL_ORIGIN, verify_vetter_channel_request


@dataclass(frozen=True)
class ChannelBinding:
    invocation_id: str
    model: str
    lifetime: float = 120
    requests: int = 4
    input_bytes: int = 1024 * 1024
    output_bytes: int = 4 * 1024 * 1024

    def __post_init__(self):
        if (not isinstance(self.invocation_id, str) or len(self.invocation_id) != 64
                or any(c not in '0123456789abcdef' for c in self.invocation_id)
                or not isinstance(self.model, str) or not self.model
                or len(self.model) > 128):
            raise ModelRoutingError('Invalid channel binding')
        if (type(self.lifetime) not in (int, float) or not math.isfinite(self.lifetime)
                or not 1 <= self.lifetime <= 300):
            raise ModelRoutingError('Invalid channel lifetime')
        for value, ceiling in ((self.requests, 16), (self.input_bytes, 4 * 1024 * 1024),
                               (self.output_bytes, 8 * 1024 * 1024)):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ModelRoutingError('Invalid channel budget')


def connected_socket(fd):
    """Duplicate an already-connected unnamed socketpair; never dial a path/URL."""
    duplicate = os.dup(fd)
    try:
        conn = socket.socket(fileno=duplicate)
    except BaseException:
        os.close(duplicate)
        raise
    try:
        if (conn.family != socket.AF_UNIX or conn.type != socket.SOCK_STREAM
                or conn.getsockname() not in ('', b'') or conn.getpeername() not in ('', b'')
                or conn.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
            raise ModelRoutingError('Channel requires an unnamed connected socketpair')
        return conn
    except BaseException:
        conn.close()
        raise


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode()


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ModelRoutingError('Duplicate channel JSON key')
        result[key] = value
    return result


def _constant(value):
    raise ModelRoutingError('Nonfinite channel JSON number')


def _float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ModelRoutingError('Nonfinite channel JSON number')
    return result


def _read_exact(conn, length, deadline):
    result = bytearray()
    while len(result) < length:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Channel expired')
        conn.settimeout(remaining)
        chunk = conn.recv(length - len(result))
        if not chunk:
            raise EOFError('Channel closed')
        result.extend(chunk)
    return bytes(result)


def receive(conn, limit, deadline):
    length = struct.unpack('!I', _read_exact(conn, 4, deadline))[0]
    if not 1 <= length <= limit:
        raise ModelRoutingError('Channel frame exceeds remaining budget')
    raw = _read_exact(conn, length, deadline)
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs,
                           parse_constant=_constant, parse_float=_float)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ModelRoutingError('Invalid channel JSON') from exc
    return value, length


def send(conn, raw, limit, deadline):
    remaining = deadline - time.monotonic()
    if not 1 <= len(raw) <= limit or remaining <= 0:
        raise ModelRoutingError('Channel response exceeds budget or lifetime')
    conn.settimeout(remaining)
    conn.sendall(struct.pack('!I', len(raw)) + raw)


class VetterChannelClient:
    """Explicit client API; failure permanently revokes this client's capability."""
    def __init__(self, binding: ChannelBinding, fd: int = 0):
        self.binding = binding
        self.conn = connected_socket(fd)
        self.deadline = time.monotonic() + binding.lifetime
        self.sequence = 0
        self.input_left = binding.input_bytes
        self.output_left = binding.output_bytes

    def responses(self, body):
        try:
            if self.sequence >= self.binding.requests:
                raise ModelRoutingError('Channel request budget exhausted')
            value = dict(version=1, invocation_class='native-vetter',
                         invocation_id=self.binding.invocation_id, origin=VETTER_CHANNEL_ORIGIN,
                         provider='openai-codex', billing='subscription',
                         sequence=self.sequence, body=body)
            verify_vetter_channel_request(value, invocation_id=self.binding.invocation_id,
                                          model=self.binding.model, sequence=self.sequence)
            raw = encode(value)
            self.sequence += 1  # consume before dispatch; ambiguous replies never retry
            send(self.conn, raw, self.input_left, self.deadline)
            self.input_left -= len(raw)
            reply, size = receive(self.conn, self.output_left, self.deadline)
            self.output_left -= size
            if (not isinstance(reply, dict) or set(reply) != {'sequence', 'response'}
                    or type(reply['sequence']) is not int
                    or reply['sequence'] != self.sequence - 1
                    or not isinstance(reply['response'], dict)):
                raise ModelRoutingError('Invalid channel reply')
            return reply['response']
        except BaseException:
            self.close()
            raise

    def close(self):
        self.conn.close()
