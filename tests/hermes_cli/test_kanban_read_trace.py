"""Opt-in BEGIN-origin evidence must appear before a held counts read completes."""
import logging
import threading

from hermes_cli import kanban_session_activity as activity
from tests.hermes_cli import test_kanban_annotation_host as helpers


def test_counts_reports_ongoing_read_before_release(tmp_path, monkeypatch, caplog):
    path = tmp_path / 'kanban.db'
    writer = helpers._board(path, [('child', 'todo', 's1')])
    writer.execute('PRAGMA journal_mode=WAL')
    monkeypatch.setenv('HERMES_KANBAN_READ_TRACE', '1')
    warned = threading.Event()
    original = activity._counts_on
    checked = []

    class Notice(logging.Handler):
        def emit(self, record):
            if record.name == 'hermes_cli.kanban_read_trace' and 'BEGIN read held' in record.getMessage():
                warned.set()

    handler = Notice()
    logger = logging.getLogger('hermes_cli.kanban_read_trace')
    logger.addHandler(handler)
    caplog.set_level(logging.WARNING, logger=logger.name)

    def held(conn, statuses, **kwargs):
        if not checked:
            conn.execute('SELECT id FROM tasks').fetchall()
            writer.execute("UPDATE tasks SET status='running' WHERE id='child'")
            _, frames, backfilled = writer.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
            assert frames > backfilled  # actual fixture snapshot pins WAL
            assert warned.wait(12), 'no BEGIN-origin warning while counts transaction is still held'
            assert conn.in_transaction
            checked.append(True)
        return original(conn, statuses, **kwargs)

    monkeypatch.setattr(activity, '_counts_on', held)
    try:
        reads, complete = activity._read_board(path, parked=False, stalled=False)
        assert complete and reads['active'] == {'s1': 1}
        _, frames, backfilled = writer.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
        assert frames == backfilled
        messages = [r.getMessage() for r in caplog.records if r.name == logger.name]
        assert len(messages) == 1
        assert '_read_board' in messages[0] and 'native_tid=' in messages[0]
        assert 'test_counts_reports_ongoing_read_before_release' in messages[0]
        assert str(path) not in messages[0] and 'UPDATE tasks' not in messages[0]
    finally:
        logger.removeHandler(handler)
        writer.close()
