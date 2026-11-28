"""Real STRICT sender/SQLite custody; controlled receiver, not Board proof."""
import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_human_unblock as human
from hermes_cli import kanban_replay_journal as journal
from hermes_cli import kanban_sync_client as client
from tests.hermes_cli import test_kanban_replay_sender as sender_tests

live = sender_tests.live


@pytest.mark.parametrize('lose_reply', [False, True])
def test_strict_human_command_keeps_original_wire_and_outcome(live, lose_reply):
    task = kb.create_task(live, title='typed strict fixture', assignee='worker')
    with kb.write_txn(live):
        live.execute('UPDATE tasks SET sync_version=7 WHERE id=?', (task,))
        live.execute('DELETE FROM kanban_sync_outbox')
    snapshot = dict(expected_identity='a' * 32 + ':' + 'b' * 32,
                    expected_revision=7, operation_prefix='human1:' + 'a' * 32 + ':')
    original = human.freeze(live, 'default', 'macbook', task, snapshot, None, lambda conn: None)
    receiver = sender_tests.Receiver()
    receiver.lose_reply = lose_reply
    if lose_reply:
        with pytest.raises(OSError, match='reply lost'):
            client.push(live, receiver, 'default', 'macbook', primary=True, max_batches=1)
        assert human.command(live, original['op_id'])['result_json'] is None
        assert journal.pending_wire(live) is not None
        receiver.lose_reply = False
    result = client.push(live, receiver, 'default', 'macbook', primary=True, max_batches=1)
    assert result.applied == 1
    assert len(receiver.sent) == 1
    wire = dict(receiver.sent[0])
    wire.pop('replay')
    assert human.canonical(wire) == original['request_json']
    assert journal.pending_wire(live) is None
    stored = human.command(live, original['op_id'])
    assert stored['delivery_state'] == 'applied'
    assert json.loads(stored['result_json']) == dict(client_op_id=original['op_id'], status='applied', version=7)
    assert not live.execute('SELECT 1 FROM kanban_sync_outbox WHERE op_id=?', (original['op_id'],)).fetchone()
