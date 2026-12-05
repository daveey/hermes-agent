"""Wire/capability regressions; ordinary OAuth routes remain fail-closed."""
import copy
import os
import socket
import struct
import threading
import time
import unittest

from agent.class_routing.channel import (
    ChannelBinding, VetterChannelClient, connected_socket, encode, receive, send,
)
from agent.class_routing.policy import ModelRoutingError
from agent.class_routing.wire import (
    VETTER_CHANNEL_ORIGIN, verify_endpoint, verify_vetter_channel_request,
)


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.binding = ChannelBinding('a' * 64, 'subscription-model')
        self.value = dict(version=1, invocation_class='native-vetter', invocation_id='a' * 64,
                          origin=VETTER_CHANNEL_ORIGIN, provider='openai-codex',
                          billing='subscription', sequence=0,
                          body={'model': 'subscription-model', 'input': 'hello'})

    def verify(self, value):
        verify_vetter_channel_request(value, invocation_id=self.binding.invocation_id,
                                      model=self.binding.model, sequence=0)

    def test_valid_exact_route(self):
        self.verify(self.value)

    def test_every_identity_field_is_fenced(self):
        mutations = dict(version=True, invocation_class='interactive', invocation_id='b' * 64,
                         origin='http://127.0.0.1:8765/v1/responses', provider='openrouter',
                         billing='metered', sequence=True)
        for key, value in mutations.items():
            with self.subTest(key=key), self.assertRaises(ModelRoutingError):
                self.verify(dict(self.value, **{key: value}))

    def test_other_origins_and_paid_providers_refused(self):
        for origin in ('https://api.openai.com/v1/responses', 'https://example.com',
                       'pool-llm+fd://native-vetter/v1/responses?url=x',
                       'pool-llm+fd://native-vetter/v1/responses/', ''):
            with self.subTest(origin=origin), self.assertRaises(ModelRoutingError):
                self.verify(dict(self.value, origin=origin))

    def test_no_extra_envelope_or_provider_overrides(self):
        with self.assertRaises(ModelRoutingError):
            self.verify(dict(self.value, authorization='private'))
        for key in ('base_url', 'headers', 'extra_body', 'store', 'stream', 'previous_response_id'):
            value = copy.deepcopy(self.value)
            value['body'][key] = 'override'
            with self.subTest(key=key), self.assertRaises(ModelRoutingError):
                self.verify(value)

    def test_other_model_and_remote_tools_refused(self):
        for update in ({'model': 'paid-model'}, {'tools': [{'type': 'web_search'}]},
                       {'tools': [{'type': 'mcp', 'server_url': 'https://example.com'}]}):
            value = copy.deepcopy(self.value)
            value['body'].update(update)
            with self.subTest(update=update), self.assertRaises(ModelRoutingError):
                self.verify(value)

    def test_generic_endpoint_does_not_accept_channel_or_loopback(self):
        for url in (VETTER_CHANNEL_ORIGIN, 'http://127.0.0.1:8765', 'https://example.com'):
            with self.subTest(url=url), self.assertRaises(ModelRoutingError):
                verify_endpoint(url, 'openai-codex', wire=True)

    def test_binding_hard_maxima(self):
        for updates in ({'lifetime': 301}, {'lifetime': float('nan')}, {'requests': 17},
                        {'requests': True}, {'input_bytes': 4194305},
                        {'output_bytes': 8388609}, {'invocation_id': 'bad'}):
            with self.subTest(updates=updates), self.assertRaises(ModelRoutingError):
                ChannelBinding(**(dict(invocation_id='a' * 64, model='m') | updates))

    def test_unnamed_connected_socket_required(self):
        fd = os.open(os.devnull, os.O_RDONLY)
        try:
            with self.assertRaises(OSError):
                connected_socket(fd)
        finally:
            os.close(fd)
        left, right = socket.socketpair()
        try:
            conn = connected_socket(left.fileno())
            conn.close()
        finally:
            left.close(); right.close()

    def test_strict_json_and_budget_framing(self):
        for raw in (b'{"a":1,"a":2}', b'{"n":NaN}', b'\xff', b'{}x'):
            left, right = socket.socketpair()
            try:
                left.sendall(struct.pack('!I', len(raw)) + raw)
                with self.subTest(raw=raw), self.assertRaises(ModelRoutingError):
                    receive(right, 100, time.monotonic() + 2)
            finally:
                left.close(); right.close()
        left, right = socket.socketpair()
        try:
            left.sendall(struct.pack('!I', 101))
            with self.assertRaises(ModelRoutingError):
                receive(right, 100, time.monotonic() + 2)
        finally:
            left.close(); right.close()

    def test_real_client_frame_and_reply(self):
        left, right = socket.socketpair()
        errors = []
        def server():
            try:
                request, size = receive(right, 4096, time.monotonic() + 2)
                self.verify(request)
                self.assertGreater(size, 0)
                send(right, encode({'sequence': 0, 'response': {'output': []}}), 4096,
                     time.monotonic() + 2)
            except BaseException as exc:
                errors.append(exc)
            finally:
                right.close()
        thread = threading.Thread(target=server)
        thread.start()
        client = VetterChannelClient(self.binding, left.fileno())
        left.close()
        try:
            self.assertEqual(client.responses(self.value['body']), {'output': []})
        finally:
            client.close(); thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_truncated_reply_consumes_and_revokes(self):
        left, right = socket.socketpair()
        client = VetterChannelClient(self.binding, left.fileno())
        left.close()
        right.sendall(struct.pack('!I', 10) + b'{}')
        right.shutdown(socket.SHUT_WR)
        try:
            with self.assertRaises(EOFError):
                client.responses(self.value['body'])
            self.assertEqual(client.sequence, 1)
            self.assertEqual(client.conn.fileno(), -1)
        finally:
            right.close(); client.close()
