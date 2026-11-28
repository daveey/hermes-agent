"""Frozen Core commands against cold-DO identity discontinuities.

Raw storage changes are explicit isolated offline fault fixtures, not claims
that ordinary row ingress allows task resurrection or writing created_on.
The server is stopped/reaped before edits and restarted before real CLI I/O.
"""
import json
import sqlite3

import pytest

from hermes_cli import kanban_human_unblock as human
from hermes_cli import kanban_sync_client as client
from tests.hermes_cli import test_kanban_human_unblock_board as base
from tests.hermes_cli import test_kanban_human_unblock_strict_board as strict

server = strict.server
composed = strict.composed


def task_store(server, task):
    for path in (server['state'] / 'v3/do/hermes-mailbox-Board').glob('*.sqlite'):
        if path.name == 'metadata.sqlite':
            continue
        with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
            if db.execute('SELECT 1 FROM tasks WHERE uid=?', (task,)).fetchone():
                return path
    raise AssertionError('isolated exact task store missing')


@pytest.mark.parametrize('use_strict', [False, True])
@pytest.mark.parametrize('change', ['delete', 'recreate', 'home-move'])
def test_frozen_unapplied_cli_cannot_cross_identity(composed, server, tmp_path, use_strict, change, capsys, monkeypatch):
    conn, hub, board, task = composed
    if use_strict:
        strict.strict_enroll(conn, hub, board, task, tmp_path)
    frozen = human.freeze(conn, board, hub.ident.gateway, task,
                          human.preflight(hub, board, task), None, lambda c: None)
    path = task_store(server, task)
    server['stop']()
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        original = dict(db.execute('SELECT * FROM tasks WHERE uid=?', (task,)).fetchone())
        if change == 'home-move':
            db.execute("UPDATE tasks SET created_on='other-home' WHERE uid=?", (task,))
        else:
            db.execute('DELETE FROM tasks WHERE uid=?', (task,))
            if change == 'recreate':
                columns = ','.join(original)
                placeholders = ','.join('?' for _ in original)
                db.execute(f'INSERT INTO tasks ({columns}) VALUES ({placeholders})', tuple(original.values()))
    server['start']()
    # All I/O after the controlled discontinuity is the actual CLI/sender and
    # authenticated HTTP. Generic ingress correctly forbids the raw fixtures.
    before = hub._call('GET', f'/v2/boards/{board}/snapshot')
    real = client.Hub._call
    sent = []
    def observe(self, method, route, *args, **kwargs):
        if method == 'POST' and route.endswith('/ops') and args and any(
                op.get('op') == human.KIND for op in args[0].get('ops', [])):
            sent.append((method, route, json.loads(json.dumps(args[0]))))
        return real(self, method, route, *args, **kwargs)
    monkeypatch.setattr(client.Hub, '_call', observe)
    outcomes = [base.unblock(task)]
    assert outcomes[0] != 0, capsys.readouterr()
    stored = human.command(conn, frozen['op_id'])
    assert stored['request_json'] == frozen['request_json']
    assert stored['delivery_state'] != 'applied'
    if sent:
        # Replay the SAME rejected command, not a new operator invocation after
        # a definitive refusal (which intentionally captures a new episode).
        method, route, body = sent[-1]
        replay = real(hub, method, route, body)
        assert replay['results'][0]['status'] == 'rejected', replay
    else:
        # A missing/foreign current row may conservatively defer before send.
        # Retrying that unknown invocation must keep the original command.
        assert stored['delivery_state'] in ('pending', 'unknown')
        outcomes.append(base.unblock(task))
        assert outcomes[-1] != 0, capsys.readouterr()
    assert human.command(conn, frozen['op_id'])['request_json'] == frozen['request_json']
    assert conn.execute(f'SELECT COUNT(*) FROM {human.TABLE}').fetchone()[0] == 1
    assert hub._call('GET', f'/v2/boards/{board}/snapshot') == before
    assert not [e for e in before['task_events'] if e['task_id'] == task and e['kind'] == 'unblocked']
    print(json.dumps(dict(transport='STRICT' if use_strict else 'legacy', discontinuity=change,
                          cli_exit=outcomes, command_count=1, canonical_effects=0)))
