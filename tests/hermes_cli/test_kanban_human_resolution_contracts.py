"""Canonical-only observations and exact-episode owner delivery contracts.

Raw local stops below are legacy residue fixtures, not authenticated Board proof.
Owner escalation uses the real producer and creator-comment transaction.
"""
import json
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_spend_decision as decision
from hermes_cli import kanban_spend_human_resolution as human
from hermes_cli import kanban_spend_reviewer as reviewer
from tests.hermes_cli import test_kanban_human_unblock as helpers

kanban_home = helpers.kanban_home


@pytest.fixture
def stopped(kanban_home):
    helpers.support.write_routed_sync_config(kanban_home, True)
    with kbc.connect_closing() as conn:
        sync.set_identity(conn, 'board', 'home')
        sync.set_mode(conn, 'primary')
        owner = kb.create_task(conn, title='recorded decision owner', assignee='default')
        task = kb.create_task(conn, title='legacy unresolved residue', assignee='default', creator_task_id=owner)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='triage',block_kind='needs_input',human_request=NULL WHERE id=?", (task,))
            kb._append_event(conn, task, decision.EVENT, {'cause': 'scope_stopped', 'reason': 'finish original acceptance'})
        stop = decision.strict_episode(conn, task)
        assert stop is not None
        yield conn, owner, task, reviewer.episode_of(stop)


@pytest.mark.parametrize('outcome', ['resolved', 'unresolved', 'offline', 'resync'])
def test_observation_closes_transport_and_distinguishes_absence(stopped, monkeypatch, outcome):
    from hermes_cli import kanban_sync_client as client
    conn, _owner, task, _episode = stopped
    calls = []
    class Hub:
        ident = SimpleNamespace(gateway='home')
        def __init__(self, identity, *, deadline):
            import time
            assert 0 < deadline - time.monotonic() <= 5
        def decision_retain_capability(self, board):
            calls.append(('capability', board))
            return {'decision_retain': 1, 'human_unblock': 1}
        def human_block_preflight(self, board, tid):
            assert not conn.in_transaction
            calls.append((board, tid))
            if outcome == 'offline':
                raise OSError('fixture outage')
            if outcome == 'resync':
                raise client.Resync('fixture resync')
            return helpers.snapshot() | {'task': task, 'resolution': outcome}
        def close(self):
            calls.append('close')
    monkeypatch.setattr(client, 'load_identity', lambda: object())
    monkeypatch.setattr(client, 'Hub', Hub)
    assert human.observe(conn, task) == (outcome if outcome in ('resolved', 'unresolved') else 'unavailable')
    assert calls == [('capability', 'board'), ('board', task), 'close']


@pytest.mark.parametrize('mode,state,writer', [('shadow', True, False), ('primary', False, False), ('primary', True, True)])
def test_observation_never_probes_without_all_read_guards(stopped, monkeypatch, mode, state, writer):
    from hermes_cli import kanban_sync_client as client
    conn, _owner, task, _episode = stopped
    monkeypatch.setattr(sync, 'board_mode', lambda c: mode)
    monkeypatch.setattr(sync, 'sync_state', lambda c: {'board_id': 'board'} if state else None)
    monkeypatch.setattr(client, 'load_identity', lambda: pytest.fail('ineligible observation reached HTTP'))
    if writer:
        with kb.write_txn(conn):
            assert human.observe(conn, task) == 'unavailable'
    else:
        assert human.observe(conn, task) == 'unavailable'


@pytest.mark.parametrize('observation', ['unresolved', 'unavailable'])
def test_no_proof_diagnostic_delivers_to_real_creator_once(stopped, observation):
    conn, owner, task, episode = stopped
    for _ in range(3):
        human.diagnose(conn, task, episode, observation)
    events = list(conn.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?',
                               (task, 'spend_review_human_' + observation)))
    assert len(events) == 1
    payload = json.loads(events[0]['payload'])
    assert payload['episode'] == episode
    assert ('absent' in payload['reason']) == (observation == 'unresolved')
    assert ('NOT been established' in payload['reason']) == (observation == 'unavailable')
    deliveries = list(conn.execute("SELECT * FROM task_events WHERE task_id=? AND kind='hold_creator_notified'", (owner,)))
    assert len(deliveries) == 1
    assert json.loads(deliveries[0]['payload'])['source_task_id'] == task
    comments = list(conn.execute("SELECT body FROM task_comments WHERE task_id=? AND author='kanban-decision-notice'", (owner,)))
    assert len(comments) == 1 and task in comments[0][0]
    assert kb.get_task(conn, task).status == 'triage'
    assert decision.execution_restricted(conn, task)
    assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='scope_renewed'", (task,)).fetchone()
    # Reopening the real database does not mint a second diagnostic or owner notice.
    path = conn.execute('PRAGMA database_list').fetchone()[2]
    from pathlib import Path
    with kbc.connect_closing(Path(path)) as reopened:
        human.diagnose(reopened, task, episode, observation)
        assert reopened.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='hold_creator_notified'", (owner,)).fetchone()[0] == 1


@pytest.mark.parametrize('fence', ['resolved', 'foreign-episode', 'human-request', 'ordinary', 'safety', 'frozen'])
def test_diagnostic_refuses_nonmatching_or_independent_hold(stopped, monkeypatch, fence):
    from hermes_cli import kanban_home_transfer as home
    conn, _owner, task, episode = stopped
    if fence == 'frozen':
        monkeypatch.setattr(home, 'frozen', lambda *a: True)
    with kb.write_txn(conn):
        if fence == 'human-request':
            conn.execute("UPDATE tasks SET human_request='independent ask' WHERE id=?", (task,))
        elif fence == 'ordinary':
            conn.execute('UPDATE tasks SET block_kind=NULL WHERE id=?', (task,))
        elif fence == 'safety':
            kb._append_event(conn, task, 'decision_hold_restricted', {'episode': episode, 'cause': 'safety_refusal'})
    human.diagnose(conn, task, 'foreign' if fence == 'foreign-episode' else episode,
                   'resolved' if fence == 'resolved' else 'unresolved')
    assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind LIKE 'spend_review_human_%'", (task,)).fetchone()


@pytest.mark.parametrize('fence', ['disabled', 'human', 'disposed', 'cap'])
def test_backlog_screens_independent_refusals_before_private_http(stopped, monkeypatch, fence):
    from hermes_cli import kanban_spend_caused_review as caused
    conn, _owner, task, episode = stopped
    with kb.write_txn(conn):
        kb._append_event(conn, task, decision.NOTICE, {'episode': episode})
        if fence == 'human':
            conn.execute("UPDATE tasks SET human_request='independent ask' WHERE id=?", (task,))
    if fence == 'disposed':
        monkeypatch.setattr(reviewer, '_disposed', lambda *a: True)
    elif fence == 'cap':
        monkeypatch.setattr(caused, 'grant_count', lambda *a: 2)
    monkeypatch.setattr(human, 'observe', lambda *a: pytest.fail('independent refusal performed private HTTP'))
    noticed = reviewer._notice_at(conn, task, episode)
    assert reviewer.queue_backlog(conn, now=noticed + 301, cfg=(fence != 'disabled', 2)) == []


@pytest.mark.parametrize('ask,kind,expected', [(None, 'needs_input', True), ('ask', 'needs_input', False), (None, None, False)])
def test_residue_predicates_are_independent(stopped, ask, kind, expected):
    conn, _owner, task, _episode = stopped
    with kb.write_txn(conn):
        conn.execute('UPDATE tasks SET human_request=?,block_kind=? WHERE id=?', (ask, kind, task))
    assert human.residue(conn, task) == expected
    assert not human.residue(conn, 't_absent')
