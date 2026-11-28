"""Actual CLI handler -> immutable sender -> real loopback Worker/DO -> primary pull.

Run with HERMES_COMPOSED_BOARD_URL pointing at the disposable A Board source.
No production credentials, model calls, signer or live hold writes.
"""
import argparse
import hashlib
import json
import os
import time
import uuid
from urllib.request import Request, urlopen

import pytest

from hermes_cli import kanban as cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_sync_client as client
from hermes_cli import kanban_human_unblock as human
from tests.hermes_cli import kanban_sync_support as support


def uid():
    return str(uuid.uuid4())


@pytest.fixture
def composed(tmp_path, monkeypatch):
    url = os.environ.get('HERMES_COMPOSED_BOARD_URL')
    if not url:
        if os.environ.get('HERMES_COMPOSED_REQUIRED'):
            pytest.fail('composed fixture URL required')
        pytest.skip('requires disposable loopback Board')
    assert url.startswith('http://127.0.0.1:')
    for key in ('HERMES_KANBAN_TASK', 'HERMES_KANBAN_WORKER_TASK', 'HERMES_KANBAN_DB',
                'HERMES_KANBAN_BOARD', 'HERMES_KANBAN_HOME', 'HERMES_DELEGATED_CHILD_CONTEXT'):
        monkeypatch.delenv(key, raising=False)
    home = support.kanban_home(tmp_path, monkeypatch)
    support.write_routed_sync_config(home, True)
    board = 'human-' + uuid.uuid4().hex
    gateway = 'human-' + uuid.uuid4().hex[:16]
    key = 'hmk_' + uuid.uuid4().hex

    def api(path, body, token='test-admin-key'):
        with urlopen(Request(url + path, json.dumps(body).encode(),
                             {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token}), timeout=20) as response:
            return json.load(response)

    enrolled = api('/v1/admin/gateways', {'name': gateway})
    api('/v1/enroll', {'gateway': gateway, 'code': enrolled['code'],
                       'key_sha256': hashlib.sha256(key.encode()).hexdigest()}, key)
    api(f'/v1/admin/gateways/{gateway}/machine', {'labels': ['linux', 'profile:default'],
                                               'pickup': 'explicit', 'max_card_runs': 12})
    (home / 'fixture.key').write_text(key)
    from ruamel.yaml import YAML
    yaml = YAML()
    config = yaml.load((home / 'config.yaml').read_text())
    config['kanban']['sync'].update(url=url, gateway=gateway, key_file=str(home / 'fixture.key'))
    with (home / 'config.yaml').open('w') as output:
        yaml.dump(config, output)
    hub = client.Hub(client.Identity(url, key, gateway))
    monkeypatch.setattr(client, 'load_identity', lambda: hub.ident)
    path = home / 'kanban.db'
    conn = kbc.connect(path)
    client.ensure_identity(conn, board, gateway)
    sync.set_mode(conn, 'primary')
    from hermes_cli import kanban_worker_node as worker
    sync.set_lease_client(client.HubLeaseClient(hub))
    worker.set_registry_fetch(hub.machines)
    try:
        task = kb.create_task(conn, title='isolated typed human resolution', assignee='default', runs_on=[])
        pushed = client.push(conn, hub, board, gateway, primary=True)
        assert pushed.rejected == 0, pushed
        result = hub.ops(board, [{'client_op_id': uid(), 'op': 'upsert', 'table': 'tasks', 'uid': task,
                                  'fields': {'status': 'blocked', 'block_kind': 'needs_input', 'block_recurrences': 2},
                                  'hlc': f'{time.time_ns() // 1_000_000:013d}-0000-' + gateway}])
        assert result['results'][0]['status'] == 'applied', result
        client.pull(conn, hub, board, observers=True, partition=gateway)
        assert kb.get_task(conn, task).status == 'blocked'
        yield conn, hub, board, task
    finally:
        sync.set_lease_client(None)
        worker.set_registry_fetch(None)
        conn.close()
        hub.close()


def unblock(task, *, reason=None, seen=None):
    parser = argparse.ArgumentParser()
    cli.build_parser(parser.add_subparsers())
    args = ['kanban', 'unblock', task]
    if reason:
        args += ['--reason', reason]
    if seen is not None:
        args += ['--seen', str(seen)]
    return cli._cmd_unblock(parser.parse_args(args))


def test_cli_mints_private_resolution_and_keeps_recurrence(composed, capsys):
    conn, hub, board, task = composed
    assert human.preflight(hub, board, task)['resolution'] == 'unresolved'
    assert unblock(task) == 0, capsys.readouterr()
    row = kb.get_task(conn, task)
    assert row.status == 'ready'
    assert conn.execute('SELECT block_kind,block_recurrences FROM tasks WHERE id=?', (task,)).fetchone()[:] == ('needs_input', 2)
    assert human.preflight(hub, board, task)['resolution'] == 'resolved'
    commands = [dict(row) for row in conn.execute(f'SELECT * FROM {human.TABLE}')]
    assert len(commands) == 1 and commands[0]['delivery_state'] == 'applied'
    assert json.loads(commands[0]['result_json'])['status'] == 'applied'


def test_unread_cli_refusal_captures_no_command(composed, capsys):
    conn, hub, board, task = composed
    cid = kb.add_comment(conn, task, 'default', 'Do not unblock before reading this.',
                         writer_kind='agent', writer_session='another-session')
    assert unblock(task) == 4, capsys.readouterr()
    assert human.pending(conn, task) is None
    assert kb.get_task(conn, task).status == 'blocked'
    assert human.preflight(hub, board, task)['resolution'] == 'unresolved'
    assert unblock(task, seen=cid) == 0, capsys.readouterr()


def test_frozen_unapplied_command_refuses_fresh_same_kind(composed):
    conn, hub, board, task = composed
    snapshot = human.preflight(hub, board, task)
    owned = human.freeze(conn, board, hub.ident.gateway, task, snapshot, None, lambda conn: None)
    result = hub.ops(board, [{'client_op_id': uid(), 'op': 'upsert', 'table': 'tasks', 'uid': task,
                              'fields': {'block_kind': 'needs_input'}, 'hlc': f'{time.time_ns() // 1_000_000:013d}-0000-' + hub.ident.gateway}])
    assert result['results'][0]['status'] == 'applied', result
    with pytest.raises(ValueError, match='human_unblock_identity_conflict'):
        human.execute(conn, task, guard=lambda conn: None)
    stored = human.command(conn, owned['op_id'])
    assert stored['request_json'] == owned['request_json']
    assert stored['delivery_state'] == 'rejected'
    assert human.preflight(hub, board, task)['resolution'] == 'unresolved'


@pytest.mark.parametrize('verdict', ['release', 'archive'])
def test_unblock_claim_retain_review_at_300s(composed, capsys, monkeypatch, spend_reviewer, verdict):
    from hermes_cli import kanban_spend_reviewer as reviewer
    from hermes_cli import kanban_spend_decision as decision
    conn, hub, board, task = composed
    assert unblock(task) == 0, capsys.readouterr()
    # Actual Core claim entry point obtains the canonical lease and projects its run.
    claimed = kb.claim_task(conn, task, ttl_seconds=900, claimer='fixture:unblocked')
    assert claimed is not None, sync.pop_claim_deferral(task)
    client.push(conn, hub, board, hub.ident.gateway, primary=True)
    run = conn.execute('SELECT uid FROM task_runs WHERE id=(SELECT current_run_id FROM tasks WHERE id=?)',
                       (task,)).fetchone()[0]
    quote = 'Finish the remaining integration and verify the acceptance tests'
    target = None
    if verdict == 'archive':
        target = kb.create_task(conn, title='completed replacement', assignee='default')
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='done' WHERE id=?", (target,))
        client.push(conn, hub, board, hub.ident.gateway, primary=True)
        quote = f'This card duplicates {target} which already finished the acceptance work.'
    from hermes_cli import kanban_retain_transport as transport
    data = {'version': 1, 'summary': quote, 'reason': 'scope_stopped',
            'next_step': 'Owner decides', 'release_condition': 'Scoped decision',
            'evidence': ['isolated fixture']}
    with kb.write_txn(conn):
        transport.reserve(conn, task, run, data, None)
    client.push(conn, hub, board, hub.ident.gateway, primary=True)
    retained = transport.confirm(conn, hub, board, run)
    transport.project(conn, hub, board, retained)
    client.pull(conn, hub, board, observers=True, partition=hub.ident.gateway)
    stop = decision.pending_episode(conn, task)
    assert stop and kb.get_task(conn, task).status == 'triage'
    assert human.preflight(hub, board, task)['resolution'] == 'resolved'
    with kb.write_txn(conn):
        decision.safe_ensure_producer(conn, task)
    noticed = reviewer._notice_at(conn, task, stop['uid'])
    assert noticed is not None
    monkeypatch.setattr(reviewer, 'review_after_seconds', lambda: 300)
    result = {'decision': verdict, 'reason': 'Finish integration', 'remaining_quote': quote}
    if target:
        result['target'] = target
    monkeypatch.setattr(reviewer, 'judge', lambda ctx: result)
    assert reviewer.start_due(conn, now=noticed + 299) == []
    assert reviewer.start_due(conn, now=noticed + 300) == [task]
    reviewer.wait_for_reviews()
    client.pull(conn, hub, board, observers=True, partition=hub.ident.gateway)
    assert kb.get_task(conn, task).status == ('ready' if verdict == 'release' else 'archived')
    if verdict == 'release':
        claim = kb.claim_task(conn, task, ttl_seconds=900, claimer='fixture:reviewed')
        assert claim is not None, (sync.pop_claim_deferral(task), dict(conn.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()))
    else:
        assert kb.claim_task(conn, task, ttl_seconds=900, claimer='fixture:archived') is None
