"""Composed version skew: actual CLI -> real loopback Board, old and new.

Run against a Board that serves human_unblock1 and again against an older Board
(e.g. hermes-hub da63845) via HERMES_COMPOSED_BOARD_URL. The expected outcome
follows what the Board actually serves, never a fixture claim:
  new Board  -> typed command, private mark, canonical resolution 'resolved';
  old Board  -> legacy CLI unblock, no typed command, observation 'unsupported'.
"""
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_human_unblock as human
from hermes_cli import kanban_spend_human_resolution as resolution
from tests.hermes_cli import test_kanban_human_unblock_board as board_tests

composed = board_tests.composed


def _commands(conn):
    if not conn.execute('SELECT 1 FROM sqlite_master WHERE name=?', (human.TABLE,)).fetchone():
        return []
    return [dict(row) for row in conn.execute(f'SELECT * FROM {human.TABLE}')]


def test_cli_unblock_follows_served_board_capability(composed, capsys):
    conn, hub, board, task = composed
    served = human.supported(hub, board)
    print(f'served human_unblock1={served}')
    assert board_tests.unblock(task) == 0, capsys.readouterr()
    assert kb.get_task(conn, task).status == 'ready'
    commands = _commands(conn)
    if served:
        assert len(commands) == 1 and commands[0]['delivery_state'] == 'applied'
        assert human.preflight(hub, board, task)['resolution'] == 'resolved'
        assert resolution.Reader(reads=1).observe(conn, task) == 'resolved'
    else:
        assert commands == []
        assert resolution.Reader(reads=1).observe(conn, task) == 'unsupported'


def test_capability_refusal_blocks_cli_unblock_without_legacy_downgrade(composed, capsys, monkeypatch):
    conn, hub, _board, task = composed
    from hermes_cli import kanban_sync_client as client

    def refused(self, board):
        raise client.HubError(401, 'fixture auth refusal')
    monkeypatch.setattr(type(hub), 'decision_retain_capability', refused)
    assert board_tests.unblock(task) != 0
    assert 'fixture auth refusal' in capsys.readouterr().err
    assert kb.get_task(conn, task).status == 'blocked'
    assert human.pending(conn, task) is None
