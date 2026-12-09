"""Differential proof against the actual original chain query, never a rewritten SQL oracle."""
import json
import sqlite3

import pytest

from persistence.aurora.coordination_cp.original_compression import CompressionCut
from tests._fixtures.persistence_sqlite.conversation._store.compression import _CHAIN_STEP_SQL


@pytest.fixture
def original():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''CREATE TABLE sessions (
        id TEXT PRIMARY KEY, parent_session_id TEXT, end_reason TEXT, model_config TEXT,
        source TEXT, created_source TEXT, session_key TEXT, ended_at REAL,
        started_at REAL, last_activity_at REAL);
        CREATE TABLE messages (session_id TEXT, timestamp REAL);
        CREATE INDEX idx_messages_session ON messages(session_id);''')
    yield conn
    conn.close()


def add(conn, sid, **patch):
    row = dict(id=sid, parent_session_id='root', end_reason=None, model_config=None,
               source='cli', created_source=None, session_key='peer', ended_at=None,
               started_at=1700000000.0, last_activity_at=None)
    row.update(patch)
    conn.execute('INSERT INTO sessions VALUES (:id,:parent_session_id,:end_reason,:model_config,'
                 ':source,:created_source,:session_key,:ended_at,:started_at,:last_activity_at)', row)


def cut(conn):
    return CompressionCut([dict(row) for row in conn.execute('SELECT * FROM sessions')],
                          [dict(row) for row in conn.execute('SELECT * FROM messages')])


def compare(conn):
    expected = conn.execute(_CHAIN_STEP_SQL, ('root',)).fetchone()
    actual = cut(conn).step('root')
    assert actual == (expected['id'] if expected else None)
    return actual


@pytest.mark.parametrize('raw', [None, '', '{}', 'null', '[]', '42', '{broken',
    '{"_branched_from":null,"_branched_from":"fork"}', '{"_branched_from":"fork"}',
    '{"_branched_from":false}', '{"_branched_from":0}', '{"_branched_from":[]}',
    '{"_delegate_from":null}', '{"_delegate_from":""}', '{"_reset_from":false}',
    '{"_chat_adopted":false}', '{_branched_from:"fork"}', '{}\x00garbage'])
def test_literal_json_text_first_duplicate_and_strict_validity(original, raw):
    add(original, 'root', parent_session_id=None, end_reason='compression')
    add(original, 'child', model_config=raw)
    compare(original)


@pytest.mark.parametrize('parent', [dict(), dict(source='subagent'), dict(created_source='subagent'),
    dict(model_config='{"_delegate_from":1}'),
    dict(source='subagent', model_config='{"_chat_adopted":false}'),
    dict(source='subagent', model_config='{"_chat_adopted":null}')])
@pytest.mark.parametrize('child', [dict(), dict(source='tool'), dict(source='subagent'),
    dict(created_source='subagent'), dict(created_source='subagent', model_config='{"_chat_adopted":false}'),
    dict(model_config='{"_delegate_from":""}')])
def test_original_worker_parent_and_child_predicates(original, parent, child):
    add(original, 'root', parent_session_id=None, end_reason='compression', **parent)
    add(original, 'child', **child)
    compare(original)


@pytest.mark.parametrize('left,right', [(None, None), (0, 1), (1699999999.0, 1700000000.0),
    (float.fromhex('0x1.954fc40000001p+30'), float.fromhex('0x1.954fc40000002p+30')),
    (float.fromhex('0x1.954fc40000002p+30'), float.fromhex('0x1.954fc40000001p+30')),
    (5e246, 1700000000.0), ('garbage', 1700000000.0), (-1, 0)])
@pytest.mark.parametrize('cell', ['started_at', 'last_activity_at', 'message'])
def test_exact_source_epoch_and_message_window_order(original, left, right, cell):
    add(original, 'root', parent_session_id=None, end_reason='compression')
    for sid, value in [('a', left), ('b', right)]:
        add(original, sid, **({cell: value} if cell != 'message' else {}))
        if cell == 'message':
            original.execute('INSERT INTO messages VALUES (?,?)', (sid, value))
    compare(original)


@pytest.mark.parametrize('reason,ended', [('compression', 1), ('session_reset', 1), ('tui_close', 1),
    (None, None), ('compression', None)])
def test_original_priority_then_activity_started_and_binary_id(original, reason, ended):
    add(original, 'root', parent_session_id=None, end_reason='compression')
    add(original, 'a', end_reason=reason, ended_at=ended)
    add(original, 'b', last_activity_at=1700000100.0)
    compare(original)


def test_normalizing_raw_json_changes_the_original_selected_tip(original):
    add(original, 'root', parent_session_id=None, end_reason='compression')
    raw = '{"_branched_from":null,"_branched_from":"fork"}'
    add(original, 'a', model_config=raw)
    assert compare(original) == 'a'
    original.execute('UPDATE sessions SET model_config=? WHERE id=\'a\'', (json.dumps(json.loads(raw)),))
    assert compare(original) is None


def test_snapshot_is_owned_and_no_sqlite_is_used_by_reducer(original, monkeypatch):
    add(original, 'root', parent_session_id=None, end_reason='compression')
    add(original, 'child')
    rows = [dict(row) for row in original.execute('SELECT * FROM sessions')]
    snapshot = CompressionCut(rows, [])
    rows[1]['source'] = 'tool'
    def veto(*args, **kwargs):
        pytest.fail('sqlite connect, including :memory:, is forbidden in reducer')
    monkeypatch.setattr(sqlite3, 'connect', veto)
    assert snapshot.step('root') == 'child'
    assert snapshot.step('absent') is None


@pytest.mark.parametrize('patch', [dict(id=1), dict(model_config={}), dict(started_at=True), dict(extra=1)])
def test_malformed_cut_is_refused_not_normalized(original, patch):
    add(original, 'root', parent_session_id=None, end_reason='compression')
    rows = [dict(row) | patch for row in original.execute('SELECT * FROM sessions')]
    with pytest.raises(ValueError):
        CompressionCut(rows, [])


@pytest.mark.parametrize('parent_reason,raw', [
    ('compression', None), ('compression', '{"_branched_from":null,"_branched_from":"fork"}'),
    ('compression', '{"_branched_from":"fork"}'), ('compression', '{"_reset_from":"root"}'),
    ('session_reset', '{"_reset_from":"root"}'),
    ('session_reset', '{"_reset_from":null,"_reset_from":"root"}'),
    ('session_reset', '{"_reset_from":"root","_reset_from":null}'),
    ('session_reset', None), ('tui_close', '{}')])
def test_actual_original_lineage_validator_uses_its_distinct_json_rules(original, parent_reason, raw):
    from tests._fixtures.persistence_sqlite.conversation._store.local_lineage import validate_local_lineage
    add(original, 'root', parent_session_id=None, end_reason=parent_reason)
    add(original, 'child', model_config=raw)
    original.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT)')
    receipt = dict(session_id='root', legacy_session_id='root', profile_id='default',
                   principal_id='subject', request_id='request', lineage=['root', 'child'],
                   entry=dict(session_id='child'))
    mark = json.dumps({key: receipt[key] for key in
                       ('session_id', 'profile_id', 'principal_id', 'legacy_session_id')})
    original.execute('INSERT INTO state_meta VALUES (?,?)', ('gateway.local_legacy.v1:root', mark))
    try:
        expected = validate_local_lineage(original, receipt)
    except (ValueError, TypeError, KeyError, AttributeError):
        with pytest.raises(ValueError):
            cut(original).validate(receipt, {'gateway.local_legacy.v1:root': mark})
    else:
        assert cut(original).validate(receipt, {'gateway.local_legacy.v1:root': mark}) == expected


@pytest.mark.parametrize('changed', ['missing_legacy', 'foreign_legacy', 'cycle', 'wrong_parent',
                                    'reset_wrong_parent', 'missing_parent', 'missing_child',
                                    'wrong_root', 'wrong_tip', 'new_continuation', 'noncanonical'])
def test_lineage_receipt_and_successor_guards(original, changed):
    from tests._fixtures.persistence_sqlite.conversation._store.local_lineage import validate_local_lineage
    add(original, 'root', parent_session_id=None, end_reason='compression')
    add(original, 'child')
    original.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT)')
    receipt = dict(session_id='root', legacy_session_id='root', profile_id='default',
                   principal_id='subject', request_id='request', lineage=['root', 'child'],
                   entry=dict(session_id='child'))
    mark = json.dumps({key: receipt[key] for key in
                       ('session_id', 'profile_id', 'principal_id', 'legacy_session_id')})
    saved = {'missing_legacy': {}, 'foreign_legacy': {'gateway.local_legacy.v1:root': '{}'}}.get(
        changed, {'gateway.local_legacy.v1:root': mark})
    receipt.update({
        'cycle': {'lineage': ['root', 'child', 'root', 'child']},
        'wrong_root': {'lineage': ['child']},
        'wrong_tip': {'entry': {'session_id': 'root'}},
    }.get(changed, {}))
    sql_changes = {
        'wrong_parent': [('UPDATE sessions SET parent_session_id=NULL WHERE id=?', ('child',))],
        'reset_wrong_parent': [
            ('UPDATE sessions SET end_reason=? WHERE id=?', ('session_reset', 'root')),
            ('UPDATE sessions SET parent_session_id=NULL,model_config=? WHERE id=?',
             ('{"_reset_from":"root"}', 'child'))],
        'missing_parent': [('DELETE FROM sessions WHERE id=?', ('root',))],
        'missing_child': [('DELETE FROM sessions WHERE id=?', ('child',))],
        'new_continuation': [('UPDATE sessions SET end_reason=? WHERE id=?', ('compression', 'child'))],
    }
    for statement, params in sql_changes.get(changed, []):
        original.execute(statement, params)
    if changed == 'new_continuation':
        add(original, 'grandchild', parent_session_id='child')
    if changed == 'noncanonical':
        del receipt['legacy_session_id']
    original.executemany('INSERT INTO state_meta VALUES (?,?)', saved.items())
    with pytest.raises(ValueError):
        validate_local_lineage(original, receipt)
    with pytest.raises(ValueError):
        cut(original).validate(receipt, saved)

@pytest.mark.parametrize('key', ['_branched_from', '_delegate_from', '_reset_from', '_chat_adopted'])
@pytest.mark.parametrize('value', ['"root"', 'null', 'false', '""'])
@pytest.mark.parametrize('suffix', [b'', b'\x00ignored', b',"unused":"\xff"'])
def test_blob_marker_predicates_keep_original_query_and_raw_cells(original, monkeypatch, key, value, suffix):
    add(original, 'root', parent_session_id=None, end_reason='compression', source='subagent')
    raw = ('{"'+key+'":'+value+'}').encode()
    raw = raw[:-1]+suffix+b'}' if suffix.startswith(b',') else raw+suffix
    add(original, 'child', source='subagent', model_config=raw)
    expected = original.execute(_CHAIN_STEP_SQL, ('root',)).fetchone()
    rows = [dict(row) for row in original.execute('SELECT * FROM sessions')]
    snapshot = CompressionCut(rows, [])
    def veto(*args, **kwargs):
        pytest.fail('runtime SQLite, including memory, prohibited')
    monkeypatch.setattr(sqlite3, 'connect', veto)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', veto)
    assert snapshot.step('root') == (expected['id'] if expected else None)
    assert rows[1]['model_config'] == raw
