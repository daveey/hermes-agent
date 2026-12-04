"""Typed wait IPC is lifecycle association, never machine-zero permission."""
from __future__ import annotations

import hashlib
import json
import uuid

import pytest

from hermes_cli.aurora_structural import tool_wait
from hermes_cli.worker_child_settlement import child_settlement
from tests.hermes_cli.test_worker_child_settlement import ENV, RID, TOKEN, FixtureSocket

PAYLOAD = dict(expected_run_id=RID, lease_token=TOKEN, kind='clock',
               wake_deadline_at='2099-01-01T00:00:00+00:00')


def receipt():
    identity = dict(protocol_version=1, run_id=RID, worker_id='worker-fixture',
                    operation='wait', payload=PAYLOAD)
    raw = json.dumps(identity, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
    return dict(ok=True, receipt=dict(protocol_version=1, scope='lifecycle-only', run_id=RID,
        card_id='card-fixture', worker_id='worker-fixture', operation='wait',
        request_sha256=hashlib.sha256(raw).hexdigest(), receipt_id=str(uuid.uuid4()),
        wait_id=str(uuid.uuid4()), run_status='released', accepted_at_ms=1))


def test_wait_exact_ipc_receipt(monkeypatch):
    ack = receipt()
    sock = FixtureSocket(json.dumps(ack).encode() + b'\n')
    monkeypatch.setattr('hermes_cli.worker_child_settlement.socket.socket', lambda *a: sock)
    assert child_settlement('http://cp.example', RID, 'wait', PAYLOAD, env=ENV) == ack
    assert json.loads(sock.sent)['payload'] == PAYLOAD


@pytest.mark.parametrize('change', [{'wait_id': None}, {'wait_id': 'bad'},
    {'wait_id': True}, {'wait_id': 'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA'},
    {'run_status': 'done'}, {'run_status': 'running'}])
def test_wait_invalid_receipt_refused(monkeypatch, change):
    ack = receipt()
    ack['receipt'].update(change)
    monkeypatch.setattr('hermes_cli.worker_child_settlement.socket.socket',
                        lambda *a: FixtureSocket(json.dumps(ack).encode() + b'\n'))
    with pytest.raises(RuntimeError, match='receipt mismatch'):
        child_settlement('http://cp.example', RID, 'wait', PAYLOAD, env=ENV)


@pytest.mark.parametrize('adapter', ['control_plane', 'aurora_kanban'])
@pytest.mark.parametrize('fault', ['partial', 'unsupported', 'missing_lease', 'foreign_card', 'transport'])
def test_tool_wait_advertisement_never_falls_back(monkeypatch, adapter, fault):
    from hermes_cli.control_plane import ControlPlaneClient
    from hermes_cli.aurora_kanban import AuroraKanbanClient
    env = dict(ENV, HERMES_CONTROL_PLANE_LEASE_TOKEN=TOKEN)
    tid = default_tid = 'card-fixture'
    if fault == 'partial': env.pop('HERMES_CHILD_SETTLEMENT_SOCKET')
    if fault == 'unsupported': env['HERMES_CHILD_SETTLEMENT_PROTOCOL'] = 'unsupported'
    if fault == 'missing_lease': env.pop('HERMES_CONTROL_PLANE_LEASE_TOKEN')
    if fault == 'foreign_card': tid = 'other-card'
    client = (ControlPlaneClient if adapter == 'control_plane' else AuroraKanbanClient)('http://cp.example')
    def forbidden(*a, **k): pytest.fail('advertised wait used legacy HTTP or schedule fallback')
    monkeypatch.setattr(client, 'request' if adapter == 'control_plane' else '_request', forbidden)
    monkeypatch.setattr('hermes_cli.worker_child_settlement.socket.socket',
                        lambda *a: FixtureSocket(b'{"ok":false}\n'))
    expected = ('scope unavailable' if fault in ('missing_lease', 'foreign_card')
                else 'bridge unresolved' if fault == 'transport' else 'identity unavailable')
    with pytest.raises(RuntimeError, match=expected):
        tool_wait(dict(wait={'kind': 'clock'}, deadline_at='2099-01-01T00:00:00+00:00'),
                  cli=client, tid=tid, default_tid=default_tid, actor='fixture', env=env)


@pytest.mark.parametrize('watch', [None, False, True])
def test_receipted_wait_never_follows_historical_ack_with_metadata_patch(monkeypatch, watch):
    from hermes_cli.control_plane import ControlPlaneClient
    client = ControlPlaneClient('http://cp.example')
    env = dict(ENV, HERMES_CONTROL_PLANE_LEASE_TOKEN=TOKEN)
    calls = []
    def bridged(destination, run_id, operation, payload, **kwargs):
        calls.append(payload)
        assert destination == client.base_url and run_id == RID and operation == 'wait'
        return {'ok': True, 'receipt': {'operation': 'wait'}}
    def forbidden(*a, **k): pytest.fail('post-receipt legacy metadata mutation')
    monkeypatch.setattr('hermes_cli.worker_child_settlement.child_settlement', bridged)
    monkeypatch.setattr(client, 'request', forbidden)
    response = json.loads(tool_wait(dict(wait={'kind': 'clock'}, deadline_at='2099-01-01T00:00:00+00:00', watch=watch),
        cli=client, tid='card-fixture', default_tid='card-fixture', actor='fixture', env=env))
    assert response['ok'] is True and len(calls) == 1
    assert calls[0].get('predicate', {}).get('watch') is watch
