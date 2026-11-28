"""Typed-vs-ordinary routing through actual legacy sender and pure wire API.

The receiver is controlled; HTTP and STRICT composition have separate fixtures.
"""
import json
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_actionability_transport as transport
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_human_unblock as human
from hermes_cli import kanban_sync_client as client
from hermes_cli import kanban_sync_wire as wire
from tests.hermes_cli import test_kanban_human_unblock_contracts as helpers

kanban_home = helpers.kanban_home
captured = helpers.captured


@pytest.mark.parametrize('typed', [True, False])
def test_wire_translation_preserves_frozen_command_and_ordinary_shape(captured, typed):
    _conn, task, owned, row = captured
    if typed:
        assert wire.translate(row, 'unrelated-clock') == json.loads(owned['request_json'])
    else:
        ordinary = dict(op='upsert', table_name='tasks', row_uid=task,
                        op_id='ordinary-id', fields={'title': 'ordinary update'})
        translated = wire.translate(ordinary, 'clock')
        assert translated['fields'] == {'title': 'ordinary update'}
        assert translated['op'] == 'upsert' and translated['hlc'] == 'clock'


@pytest.mark.parametrize('typed', [True, False])
def test_legacy_sender_routes_only_typed_bytes_and_original_receipt(captured, monkeypatch, typed):
    from hermes_cli import kanban_sync_parent_order as order
    from hermes_cli import kanban_sync_status_origin as origin
    from hermes_cli import kanban_sync_envelope as envelopes
    conn, task, owned, row = captured
    if not typed:
        row = dict(conn.execute("SELECT * FROM kanban_sync_outbox WHERE op='upsert' AND table_name='tasks' AND row_uid=?", (task,)).fetchone())
    result = dict(client_op_id=row['op_id'], status='applied')
    selections = iter([([row], [row], False)])
    monkeypatch.setattr(order, 'select_pending', lambda *a, **kw: next(selections))
    monkeypatch.setattr(origin, 'capability', lambda *a: {})
    monkeypatch.setattr(origin, 'absorb_clock', lambda *a: None)
    monkeypatch.setattr(transport, 'before_send', lambda *a: None)
    monkeypatch.setattr(client, '_within_batch', lambda c, rows, ops, gw: (rows, ops, []))
    monkeypatch.setattr(envelopes, 'prune_parents', lambda *a: None)
    original_out, original_result = transport.outbound, transport.record_result
    outbound, receipts, received = [], [], []
    def out(c, r):
        assert r['op'] == human.KIND
        outbound.append(r['op_id'])
        return original_out(c, r)
    def record(c, r, res):
        assert r['op'] == human.KIND
        receipts.append(res)
        return original_result(c, r, res)
    def ops(board, values):
        received.extend(values)
        return {'results': [result]}
    monkeypatch.setattr(transport, 'outbound', out)
    monkeypatch.setattr(transport, 'record_result', record)
    pushed = client._push_legacy(conn, SimpleNamespace(ops=ops), 'board', 'home', primary=True, max_batches=1)
    assert pushed.applied == 1
    assert outbound == ([owned['op_id']] if typed else [])
    assert receipts == ([result] if typed else [])
    if typed:
        assert received == [json.loads(owned['request_json'])]
        assert human.command(conn, owned['op_id'])['result_json'] == human.canonical(result)
    else:
        assert received[0]['op'] == 'upsert'
        assert not conn.execute('SELECT 1 FROM kanban_sync_outbox WHERE op_id=?', (row['op_id'],)).fetchone()
        assert human.command(conn, owned['op_id'])['result_json'] is None
