"""Exact child IPC contract; synthetic sockets never contact Aurora."""
from __future__ import annotations


import hashlib
import io
import json
import uuid

import pytest

from hermes_cli.worker_child_settlement import child_settlement

RID = '11111111-1111-4111-8111-111111111111'
TOKEN = '22222222-2222-4222-8222-222222222222'
PAYLOAD = {'lease_token': TOKEN, 'summary': 'fixture', 'next_status': 'done'}
ENV = {'HERMES_CHILD_SETTLEMENT_PROTOCOL': '1', 'HERMES_CHILD_SETTLEMENT_SOCKET': '@test-only',
       'HERMES_CHILD_SETTLEMENT_TOKEN': 'capability-fixture', 'HERMES_CHILD_SETTLEMENT_WORKER_ID': 'worker-fixture',
       'HERMES_CONTROL_PLANE_RUN_ID': RID, 'HERMES_CONTROL_PLANE_CARD_ID': 'card-fixture'}


def reply():
    raw = json.dumps({'protocol_version': 1, 'run_id': RID, 'worker_id': 'worker-fixture',
                     'operation': 'complete', 'payload': PAYLOAD}, sort_keys=True, separators=(',', ':'),
                    ensure_ascii=True, allow_nan=False).encode('ascii')
    return {'ok': True, 'receipt': dict(protocol_version=1, scope='lifecycle-only', run_id=RID,
        card_id='card-fixture', worker_id='worker-fixture', operation='complete',
        request_sha256=hashlib.sha256(raw).hexdigest(), receipt_id=str(uuid.uuid4()),
        run_status='done', accepted_at_ms=1)}


class FixtureSocket:
    def __init__(self, response):
        self.response, self.sent, self.address = response, None, None
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def settimeout(self, value): assert value > 0
    def connect(self, value): self.address = value
    def sendall(self, value): self.sent = value
    def makefile(self, mode): return io.BytesIO(self.response)


def test_exact_ipc_request_and_receipt(monkeypatch):
    ack = reply()
    sock = FixtureSocket(json.dumps(ack).encode() + b'\n')
    monkeypatch.setattr('hermes_cli.worker_child_settlement.socket.socket', lambda *a: sock)
    assert child_settlement('http://cp.example', RID, 'complete', PAYLOAD, env=ENV) == ack
    sent = json.loads(sock.sent)
    assert sent == dict(version=1, token='capability-fixture', destination='http://cp.example',
                        run_id=RID, operation='complete', payload=PAYLOAD)
    assert sock.address == '\0test-only'


@pytest.mark.parametrize('field,value', [
    ('protocol_version', True), ('protocol_version', 2), ('scope', 'complete-custody'),
    ('run_id', str(uuid.uuid4())), ('card_id', 'foreign'), ('worker_id', 'foreign'),
    ('operation', 'block'), ('request_sha256', '0'*64), ('receipt_id', 'bad'),
    ('accepted_at_ms', True), ('accepted_at_ms', 0), ('run_status', 'unknown'),
])
def test_foreign_receipt_refused(monkeypatch, field, value):
    ack = reply()
    ack['receipt'][field] = value
    sock = FixtureSocket(json.dumps(ack).encode() + b'\n')
    monkeypatch.setattr('hermes_cli.worker_child_settlement.socket.socket', lambda *a: sock)
    with pytest.raises(RuntimeError, match='receipt mismatch'):
        child_settlement('http://cp.example', RID, 'complete', PAYLOAD, env=ENV)


@pytest.mark.parametrize('raw', [b'', b'{}', b'garbage\n', b'{"ok":false}\n', b'[]\n'])
def test_ambiguous_or_partial_reply_is_not_success(monkeypatch, raw):
    monkeypatch.setattr('hermes_cli.worker_child_settlement.socket.socket', lambda *a: FixtureSocket(raw))
    with pytest.raises(RuntimeError, match='unresolved'):
        child_settlement('http://cp.example', RID, 'complete', PAYLOAD, env=ENV)


@pytest.mark.parametrize('key', [k for k in ENV if k.startswith('HERMES_CHILD_')])
def test_partial_advertisement_never_falls_back(monkeypatch, key):
    env = dict(ENV)
    env.pop(key)
    def forbidden(*a): pytest.fail('must reject before socket construction')
    monkeypatch.setattr('hermes_cli.worker_child_settlement.socket.socket', forbidden)
    with pytest.raises(RuntimeError, match='identity unavailable'):
        child_settlement('http://cp.example', RID, 'complete', PAYLOAD, env=env)


def test_no_advertisement_preserves_legacy_behavior():
    assert child_settlement('http://cp.example', RID, 'complete', PAYLOAD, env={}) is None


@pytest.mark.parametrize('adapter', ['control_plane', 'aurora_kanban'])
@pytest.mark.parametrize('operation', ['complete', 'block'])
def test_actual_adapter_advertised_failure_cannot_use_legacy_http(monkeypatch, adapter, operation):
    from hermes_cli.control_plane import ControlPlaneClient
    from hermes_cli.aurora_kanban import AuroraKanbanClient
    for k, v in ENV.items(): monkeypatch.setenv(k, v)
    monkeypatch.setenv('HERMES_CHILD_SETTLEMENT_PROTOCOL', 'unsupported')
    client = (ControlPlaneClient if adapter == 'control_plane' else AuroraKanbanClient)('http://cp.example')
    def forbidden(*a, **k): pytest.fail('legacy mutation after advertised bridge failure')
    monkeypatch.setattr(client, 'request' if adapter == 'control_plane' else '_request', forbidden)
    with pytest.raises(RuntimeError, match='identity unavailable'):
        getattr(client, 'lease_' + operation)(RID, TOKEN)
