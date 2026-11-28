"""Real isolated HTTP replay, CLI process and conservative residue controls."""
import json
import os
import subprocess
import sys

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_human_unblock as human
from hermes_cli import kanban_sync_client as client
from hermes_cli import kanban_spend_human_resolution as resolution
from hermes_cli import kanban_spend_reviewer as reviewer
from hermes_cli import kanban_spend_decision as decision
from tests.hermes_cli import test_kanban_human_unblock_board as base

composed = base.composed


def test_real_cli_process_unblocks_and_replays(composed):
    conn, hub, board, task = composed
    env = dict(os.environ, HERMES_TEST_POLICY_ROOT=os.environ['HERMES_HOME'] + '/policy')
    def run():
        return subprocess.run([sys.executable, '-c', 'from hermes_cli.main import main; main()',
                               'kanban', 'unblock', task], env=env, text=True,
                              capture_output=True, timeout=100, check=False)
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert 'Unblocked ' + task in first.stdout
    assert human.preflight(hub, board, task)['resolution'] == 'resolved'
    second = run()
    assert second.returncode == 0, second.stdout + second.stderr
    commands = list(conn.execute(f'SELECT * FROM {human.TABLE}'))
    assert len(commands) == 1
    snapshot = hub._call('GET', f'/v2/boards/{board}/snapshot')
    events = [e for e in snapshot['task_events'] if e['task_id'] == task and e['kind'] == 'unblocked']
    assert len(events) == 1
    print(json.dumps({'entry': 'hermes_cli.main:main kanban unblock', 'first': first.stdout,
                      'restart_replay': second.stdout, 'commands': len(commands), 'canonical_unblocked': len(events)}))


def test_stale_revision_refusal_requires_new_explicit_cli_capture(composed, capsys):
    import time
    conn, hub, board, task = composed
    snapshot = human.preflight(hub, board, task)
    owned = human.freeze(conn, board, hub.ident.gateway, task, snapshot, None, lambda c: None)
    changed = hub.ops(board, [{'client_op_id': base.uid(), 'op': 'upsert', 'table': 'tasks', 'uid': task,
        'fields': {'title': 'Unrelated canonical title edit'},
        'hlc': f'{time.time_ns() // 1_000_000:013d}-0000-' + hub.ident.gateway}])
    assert changed['results'][0]['status'] == 'applied', changed
    current = human.preflight(hub, board, task)
    assert current['expected_identity'] == snapshot['expected_identity']
    assert current['expected_revision'] > snapshot['expected_revision']
    with pytest.raises(ValueError, match='revision_conflict'):
        human.execute(conn, task, guard=lambda c: None)
    refused = human.command(conn, owned['op_id'])
    assert refused['delivery_state'] == 'rejected'
    # This is a NEW operator invocation after a definitive refusal, not an
    # unknown-delivery replay or an automated safety retry.
    assert base.unblock(task) == 0, capsys.readouterr()
    commands = list(conn.execute(f'SELECT * FROM {human.TABLE} ORDER BY rowid'))
    assert len(commands) == 2 and commands[1]['op_id'] != owned['op_id']
    assert human.command(conn, owned['op_id']) == refused
    assert human.preflight(hub, board, task)['resolution'] == 'resolved'
    assert base.unblock(task) == 0, capsys.readouterr()
    assert conn.execute(f'SELECT COUNT(*) FROM {human.TABLE}').fetchone()[0] == 2


def test_reply_loss_reopen_reuses_exact_command(composed, monkeypatch):
    conn, hub, board, task = composed
    frozen = human.freeze(conn, board, hub.ident.gateway, task, human.preflight(hub, board, task), None, lambda c: None)
    real = client.Hub.ops
    sent = []
    def lose(self, board, ops, **kwargs):
        result = real(self, board, ops, **kwargs)
        if any(op.get('op') == human.KIND for op in ops):
            sent.extend(ops)
            raise OSError('controlled reply loss AFTER real canonical commit')
        return result
    monkeypatch.setattr(client.Hub, 'ops', lose)
    with pytest.raises(OSError, match='reply loss'):
        human.execute(conn, task, guard=lambda c: None)
    assert human.preflight(hub, board, task)['resolution'] == 'resolved'
    assert human.pending(conn, task)['op_id'] == frozen['op_id']
    monkeypatch.setattr(client.Hub, 'ops', real)
    path = conn.execute('PRAGMA database_list').fetchone()[2]
    with kbc.connect_closing(Path(path)) as reopened:
        result = human.execute(reopened, task, guard=lambda c: None)
        assert result['status'] == 'applied'
        stored = human.command(reopened, frozen['op_id'])
        assert stored['request_json'] == frozen['request_json'] == human.canonical(sent[0])
        assert reopened.execute(f'SELECT COUNT(*) FROM {human.TABLE}').fetchone()[0] == 1
    # Historical exact ACK does not mutate a freshly asserted successor hold.
    fresh = hub.ops(board, [{'client_op_id': base.uid(), 'op': 'block', 'task': task, 'kind': 'needs_input'}])
    assert fresh['results'][0]['status'] == 'applied', fresh
    replay = hub.ops(board, [json.loads(frozen['request_json'])])
    assert replay['results'][0] == result
    assert human.preflight(hub, board, task)['resolution'] == 'unresolved'


@pytest.mark.parametrize('observation', ['unresolved', 'unavailable'])
def test_local_forged_history_cannot_bypass_preflight(composed, monkeypatch, spend_reviewer, observation):
    conn, _hub, _board, task = composed
    # Historical/no-proof local residue and plausible public event names are not private authority.
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='triage',human_request=NULL WHERE id=?", (task,))
        kb._append_event(conn, task, 'unblocked', {'actor': 'operator'})
        kb._append_event(conn, task, 'claimed', {})
        kb._append_event(conn, task, 'spend_budget_triaged', {'cause': 'scope_stopped', 'reason': 'Finish real integration'})
        stop = decision.pending_episode(conn, task)
        kb._append_event(conn, task, decision.NOTICE, {'episode': stop['uid']})
    if observation == 'unavailable':
        monkeypatch.setattr(client.Hub, 'human_block_preflight', lambda *a: (_ for _ in ()).throw(OSError('offline')))
    assert resolution.observe(conn, task) == observation
    assert not reviewer.eligible(conn, task, stop['uid'])
    monkeypatch.setattr(reviewer, 'judge', lambda ctx: pytest.fail('no canonical proof reached judge'))
    noticed = reviewer._notice_at(conn, task, stop['uid'])
    for offset in (300, 600, 900):
        assert reviewer.start_due(conn, now=noticed + offset) == []
    assert conn.execute('SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind=?',
                        (task, 'spend_review_human_' + observation)).fetchone()[0] == 1
    assert kb.get_task(conn, task).status == 'triage'
    assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='spend_review_started'", (task,)).fetchone()
