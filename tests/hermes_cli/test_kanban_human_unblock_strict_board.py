"""Actual Core STRICT journal/sender and CLI against the isolated Worker/DO.

The fixture starts its own wrangler in pytest's isolated temporary directory.
Only receipt-attestation scalar evidence is read there (SQLite mode=ro);
all canonical writes use authenticated loopback HTTP, never direct SQL.
"""
import json
import sqlite3
import os
import signal
import socket
import subprocess
from pathlib import Path
from urllib.request import urlopen

from tests.waiting import wait_until

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_human_unblock as human
from hermes_cli import kanban_replay_journal as journal
from hermes_cli import kanban_sync_client as client
from tests.hermes_cli import test_kanban_human_unblock_board as base

@pytest.fixture
def server(tmp_path, monkeypatch):
    if not os.environ.get('HERMES_COMPOSED_BOARD_URL'):
        if os.environ.get('HERMES_COMPOSED_REQUIRED'):
            pytest.fail('composed opt-in required')
        pytest.skip('requires disposable Board checkout opt-in')
    source = os.environ.get('HERMES_COMPOSED_BOARD_SOURCE')
    if not source:
        pytest.fail('HERMES_COMPOSED_BOARD_SOURCE (hermes-hub checkout with worker/node_modules) required')
    worker = Path(source) / 'worker'
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    state = tmp_path / 'board-state'
    url = f'http://127.0.0.1:{port}'
    command = [str(worker / 'node_modules/.bin/wrangler'), 'dev', '--local', '--ip', '127.0.0.1',
               '--port', str(port), '--persist-to', str(state), '--var',
               'ADMIN_KEY_SHA256:944650a7cd0f9e14d5c4fb15edbffb7fa45fb9ed36a4fa9be3d7e5476ae51bd9',
               '--var', 'RECEIPT_ATTESTATION_EPOCH:test-receipt-epoch-1']
    proc = None
    with (tmp_path / 'wrangler.log').open('w+') as log:
        def stop():
            if proc is not None:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=20)

        def start():
            nonlocal proc
            proc = subprocess.Popen(command, cwd=worker, stdout=log, stderr=log, start_new_session=True)
            def healthy():
                if proc.poll() is not None:
                    log.seek(0)
                    pytest.fail(log.read())
                try:
                    with urlopen(url + '/health', timeout=1) as response:
                        return response.status == 200
                except OSError:
                    return False
            assert wait_until(healthy, timeout=60), 'isolated Board boot failed'
        try:
            start()
            monkeypatch.setenv('HERMES_COMPOSED_BOARD_URL', url)
            yield dict(state=state, stop=stop, start=start)
        finally:
            stop()


@pytest.fixture
def composed(server, tmp_path, monkeypatch):
    yield from base.composed.__wrapped__(tmp_path, monkeypatch)


def strict_enroll(conn, hub, board, task, tmp_path):
    root = tmp_path / 'board-state/v3/do/hermes-mailbox-Board'
    assert root.is_dir(), 'disposable wrangler state required beside checkout'
    scalars = None
    for path in root.glob('*.sqlite'):
        if path.name == 'metadata.sqlite':
            continue
        with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
            if db.execute('SELECT 1 FROM tasks WHERE uid=?', (task,)).fetchone():
                scalars = dict(db.execute('SELECT key,value FROM board_meta'))
                break
    assert scalars is not None, 'exact isolated task not found'
    prefix = f'/v2/boards/{board}/replay/'
    admin = client.Hub(client.Identity(hub.ident.url, 'test-admin-key', hub.ident.gateway))
    try:
        admin._call('POST', prefix + 'receipt-attestation', {
            'epoch': 'test-receipt-epoch-1', 'expected_floor': scalars['receipt_floor1'],
            'expected_barrier': scalars['receipt_atomic_barrier1'],
            'drain_evidence': 'https://example.invalid/isolated-B-proof'})
    finally:
        admin.close()
    cap = hub._call('GET', prefix + 'capability')
    identity = dict(board_incarnation=cap['board_incarnation'], journal_id=base.uid())
    hub._call('POST', prefix + 'slot', identity)
    initial = hub._call('GET', prefix + 'inspect')['slot']
    session = hub._call('POST', prefix + 'session', dict(identity, expected=initial))['slot']['session']
    migration = dict(identity, session=session, migration_id=base.uid(), inventory_sha256='a' * 64)
    hub._call('POST', prefix + 'drain', migration)
    hub._call('POST', prefix + 'activate', dict(migration, readiness=dict(
        inventory_sha256='a' * 64, readiness_sha256='b' * 64, unresolved='0')))
    with kb.write_txn(conn):
        journal.initialize(conn, dict(identity, gateway_principal=cap['gateway_principal'],
                                     generation='1', session=session, settled='0', pending=None,
                                     last_op_id=None, last_payload_sha256=None), board_id=board)
    assert hub._call('GET', prefix + 'inspect')['slot']['h'] == '0'


@pytest.mark.parametrize('lose_reply', [False, True])
def test_actual_strict_cli_original_result_and_reopen(composed, monkeypatch, capsys, lose_reply, tmp_path):
    conn, hub, board, task = composed
    strict_enroll(conn, hub, board, task, tmp_path)
    real = client.Hub._call
    calls = []

    def observe(self, method, path, *args, **kwargs):
        response = real(self, method, path, *args, **kwargs)
        if method == 'POST' and path.endswith('/replay/ops'):
            calls.append(args[0])
            if lose_reply and len(calls) == 1:
                raise OSError('reply lost after actual STRICT Board commit')
        return response

    monkeypatch.setattr(client.Hub, '_call', observe)
    if lose_reply:
        with pytest.raises(OSError, match='reply lost'):
            human.execute(conn, task, guard=lambda c: None)
        frozen = human.pending(conn, task)
        assert frozen is not None and journal.pending_wire(conn) is not None
        from hermes_cli import kanban_db_connect as kbc
        path = Path(conn.execute('PRAGMA database_list').fetchone()[2])
        with kbc.connect_closing(path) as reopened:
            result = human.execute(reopened, task, guard=lambda c: None)
            assert result['status'] == 'applied'
            assert human.command(reopened, frozen['op_id'])['request_json'] == frozen['request_json']
            assert journal.pending_wire(reopened) is None
    else:
        assert base.unblock(task) == 0, capsys.readouterr()
    assert human.preflight(hub, board, task)['resolution'] == 'resolved'
    assert kb.get_task(conn, task).status == 'ready'
    assert conn.execute(f'SELECT COUNT(*) FROM {human.TABLE}').fetchone()[0] == 1
    # STRICT recovers the committed original verdict by inspect after reopen;
    # it must not resend an already consumed operation even after reply loss.
    assert len(calls) == 1
    assert hub._call('GET', f'/v2/boards/{board}/replay/inspect')['slot']['h'] == '1'
    snapshot = hub._call('GET', f'/v2/boards/{board}/snapshot')
    assert len([e for e in snapshot['task_events'] if e['task_id'] == task and e['kind'] == 'unblocked']) == 1
    print(json.dumps(dict(transport='real STRICT HTTP', lost_reply=lose_reply,
                          sends=len(calls), canonical_unblocked=1, retained_commands=1)))
