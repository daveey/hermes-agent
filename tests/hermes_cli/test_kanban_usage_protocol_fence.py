"""Persistent v2 writer downgrade prerequisite, not producer activation. [daveey]"""
import json
import sqlite3

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing


@pytest.fixture
def board_home(monkeypatch, tmp_path):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    return tmp_path


@pytest.mark.parametrize('lane', ['ready', 'review'])
@pytest.mark.parametrize('protocol', [1, '2', 2.0, None])
def test_real_claim_requires_protocol2_and_new_writer_keeps_healthy_progress(board_home, lane, protocol):
    with connect_closing() as conn:
        tid = kb.create_task(conn, title='writer fence fixture', assignee='default')
        if lane == 'review':
            conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
        claim = kb.claim_task if lane == 'ready' else kb.claim_review_task
        conn.create_function('hermes_usage_protocol', 0, lambda: protocol)
        with pytest.raises(sqlite3.DatabaseError, match='usage protocol 2 required'):
            claim(conn, tid)
        assert kb.get_task(conn, tid).status == lane
        from hermes_cli.kanban_usage_protocol import register
        register(conn)
        assert claim(conn, tid) is not None


def test_unregistered_connection_can_read_but_not_mutate_after_reopen(board_home):
    with connect_closing() as conn:
        tid = kb.create_task(conn, title='old writer fixture', assignee='default')
        path = kb.kanban_db_path()
    with sqlite3.connect(path) as old:
        assert old.execute('SELECT status FROM tasks WHERE id=?', (tid,)).fetchone()[0] == 'ready'
        with pytest.raises(sqlite3.OperationalError, match='hermes_usage_protocol'):
            old.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
    with connect_closing() as new:
        assert kb.claim_task(new, tid) is not None


def test_protocol_flag_alone_cannot_publish_v2_instance_final(board_home):
    with connect_closing() as conn:
        tid = kb.create_task(conn, title='no instance finals', assignee='default')
        assert kb.claim_task(conn, tid)
        rid = kb.get_task(conn, tid).current_run_id
        with kb.write_txn(conn):
            kb._append_event(conn, tid, 'usage_execution_started', {'version': 2}, run_id=rid)
        payload = dict(exit_code=0, usage_final=True, usage_no_turn=False,
                       usage=dict(input_tokens=1, output_tokens=2, cache_read_tokens=3, cache_write_tokens=4))
        with pytest.raises(sqlite3.DatabaseError, match='usage cumulative seal required'):
            with kb.write_txn(conn):
                kb._append_event(conn, tid, 'worker_result', payload, run_id=rid)
        with kb.write_txn(conn):
            kb._append_event(conn, tid, 'worker_result', dict(payload, usage_final=False), run_id=rid)
        assert len(list(conn.execute("SELECT id FROM task_events WHERE kind='worker_result' AND task_id=?", (tid,)))) == 1


def test_summary_first_never_obtains_authority_from_payload_or_source_name(board_home):
    with connect_closing() as conn:
        tid = kb.create_task(conn, title='summary first fence', assignee='default')
        assert kb.claim_task(conn, tid)
        rid = kb.get_task(conn, tid).current_run_id
        payload = json.dumps(dict(exit_code=0, usage_final=True, usage_seal={'version': 2}))
        with pytest.raises(sqlite3.DatabaseError, match='usage cumulative seal required'):
            conn.execute("INSERT INTO task_events(task_id,run_id,kind,payload,created_at,origin_gateway) VALUES(?,?,'worker_result',?,1,'trusted-source')", (tid, rid, payload))


def test_known_prebegin_predecessor_migrates_on_cached_reopen(board_home):
    from hermes_cli import kanban_usage_protocol as protocol
    with connect_closing() as conn:
        tid = kb.create_task(conn, title='known predecessor', assignee='default')
        legacy = dict(protocol._legacy_triggers())
        for name, in conn.execute("SELECT name FROM sqlite_master WHERE name GLOB 'usage_protocol2_*'").fetchall():
            if name not in legacy:
                conn.execute('DROP TRIGGER ' + name)
    # The canonical initialized-path cache is deliberately NOT cleared.
    with connect_closing() as conn:
        installed = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'usage_protocol2_*'"))
        assert installed.keys() == dict(protocol._triggers()).keys()
        assert kb.claim_task(conn, tid)


@pytest.mark.parametrize('damage', ['missing', 'changed'])
def test_partial_new_fence_never_migrates_as_known_predecessor(board_home, damage):
    with connect_closing() as conn:
        kb.create_task(conn, title='unknown prebegin schema', assignee='default')
        conn.execute('DROP TRIGGER usage_protocol2_prebegin_insert')
        if damage == 'changed':
            conn.execute('CREATE TRIGGER usage_protocol2_prebegin_insert BEFORE INSERT ON task_events BEGIN SELECT 1; END')
    with pytest.raises(sqlite3.DatabaseError, match='usage_protocol_schema_unknown'):
        with connect_closing():
            pass


def test_unknown_fence_schema_refuses_reopen_instead_of_silently_accepting_it(board_home):
    with connect_closing() as conn:
        tid = kb.create_task(conn, title='unknown schema fixture', assignee='default')
        conn.execute('DROP TRIGGER usage_protocol2_writer_1')
        conn.execute('CREATE TRIGGER usage_protocol2_writer_1 BEFORE UPDATE ON tasks BEGIN SELECT 1; END')
    with pytest.raises(sqlite3.DatabaseError, match='usage_protocol_schema_unknown'):
        with connect_closing():
            pass
    # Inspection stays available. Unknown schema is not repaired by dropping history.
    with sqlite3.connect(kb.kanban_db_path()) as old:
        assert old.execute('SELECT status FROM tasks WHERE id=?', (tid,)).fetchone()[0] == 'ready'
