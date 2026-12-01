"""Independent exact-head probes: disposable clients, real public CLI dispatch."""
import argparse
import json
import pytest
from tests.hermes_cli import test_kanban_actionability_aurora_record as h

env = h.env


def cli(operation, path):
    from hermes_cli.kanban import kanban_command
    return kanban_command(argparse.Namespace(kanban_action='record-actionability',
        operation=operation, request_file=str(path), board=None))


def prepare(env, tmp_path, capsys, status):
    from hermes_cli import kanban_cli_native
    env.setattr(kanban_cli_native, 'offered', lambda args: None)
    c = h.Client([h.card('t_1', status, owning_session_id='owner-chat')])
    env.setattr(h.aurora, 'client_if_enabled', lambda: c)
    env.setattr(h.record.time, 'time', lambda: h.NOW)
    path = tmp_path / 'request.json'
    path.write_text(json.dumps({'task_id': 't_1', **h.obligation()}))
    assert cli('preview', path) == 0
    value = json.loads(capsys.readouterr().out)
    path.write_text(json.dumps({k: value[k] for k in ('op_id', 'request_sha256')}))
    return c, path, value


def new_episode(c, status):
    # CP PATCH increments cards.version, preserves actionability metadata, and
    # accepts each of these statuses. A new running attempt changes run identity.
    card = c.cards['t_1']
    for intermediate in ('ready', 'running', status):
        card.update(status=intermediate, version=card['version'] + 1)
        card['current_run_id'] = 'successor-run' if intermediate == 'running' else None


@pytest.mark.parametrize('status', ['triage', 'review', 'todo', 'ready', 'running'])
def test_public_cli_rejects_unapplied_preview_from_previous_episode(env, tmp_path, capsys, status):
    c, path, _value = prepare(env, tmp_path, capsys, status)
    new_episode(c, status)
    rc = cli('apply', path)
    assert rc != 0, f'{status}: stale preview applied after another run: {capsys.readouterr().out}'
    assert not c.patches


@pytest.mark.parametrize('status', ['triage', 'review', 'todo', 'ready', 'running'])
def test_public_cli_rejects_escalation_from_previous_episode(env, tmp_path, capsys, status):
    c, path, _value = prepare(env, tmp_path, capsys, status)
    assert cli('apply', path) == 0
    capsys.readouterr()
    assert h.record.recorded(c.cards['t_1'])
    new_episode(c, status)
    env.setattr(h.record.time, 'time', lambda: h.NOW + 3600)
    rc = cli('escalate', path)
    assert rc != 0, f'{status}: old obligation escalated successor episode: {capsys.readouterr().out}'
    assert not c.comments
    assert h.record.recorded(c.cards['t_1']) is None


def test_review_census_does_not_reuse_previous_review_deadline(env, tmp_path, capsys):
    c, path, _value = prepare(env, tmp_path, capsys, 'review')
    assert cli('apply', path) == 0
    capsys.readouterr()
    assert h.aurora.report(c, now=h.NOW)['rows'][0]['escalation']['at'] == h.NOW + 3600
    new_episode(c, 'review')
    row = h.aurora.report(c, now=h.NOW)['rows'][0]
    assert not any('#actionability_contract=' in ref for ref in row['source_refs']), row


@pytest.mark.parametrize('status', ['triage', 'review', 'todo', 'ready', 'running'])
def test_unchanged_episode_replay_and_escalation_control(env, tmp_path, capsys, status):
    c, path, _value = prepare(env, tmp_path, capsys, status)
    assert cli('apply', path) == 0
    capsys.readouterr()
    assert cli('apply', path) == 0
    assert json.loads(capsys.readouterr().out)['replayed'] is True
    env.setattr(h.record.time, 'time', lambda: h.NOW + 3600)
    assert cli('escalate', path) == 0
    assert len(c.comments['t_1']) == 1
