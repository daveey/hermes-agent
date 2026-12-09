"""Whole original tail selectors over raw physical rows, not display codecs."""
import copy
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._messages import AuroraMessages
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation.messages import SQLiteMessageRepository
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp = helpers.cp
loopback_only = helpers.loopback_only


def original(conn):
    holder = SimpleNamespace(
        _read_one=lambda sql, params: conn.execute(sql, params).fetchone(),
        _read_all=lambda sql, params: conn.execute(sql, params).fetchall(),
        _read_ctx_with_timeout=lambda timeout: nullcontext(conn),
    )
    return SQLiteMessageRepository(SimpleNamespace(holder=lambda: holder))


def seed(cp, content='raw', role='user', active=1):
    conn = helpers.database()
    conn.execute('DELETE FROM messages')
    # Match the physical schema: timestamps are NOT NULL even for raw rows.
    conn.execute("INSERT INTO messages(id,session_id,role,content,active,timestamp) VALUES(1,'root','user','older',1,42)")
    conn.execute('INSERT INTO messages(id,session_id,role,content,active,timestamp) VALUES(2,?,?,?,?,42)',
                 ('root', role, content, active))
    # No fifty-row display horizon is permitted for a physical tail query.
    for mid in range(3, 65):
        conn.execute("INSERT INTO messages(id,session_id,role,content,active,timestamp) VALUES(?,'root','system','bookkeeping',1,42)", (mid,))
    conn.execute("INSERT INTO messages(id,session_id,role,content,active,timestamp) VALUES(70,'other','assistant','foreign',1,42)")
    cp.sequence = 70
    cp.sessions, cp.messages = helpers.rows(conn)
    return conn


CASES = [
    ('active_message_ids', {}), ('active_watermark', {}),
    ('latest_conversation_role', {}), ('latest_dialogue_message', {}),
    ('latest_row_id', {}), ('latest_row_id', {'require_text': False}),
    ('latest_row_id', {'offset': 1}), ('latest_row_id', {'offset': 1.8}),
    ('latest_row_id', {'role': 'assistant'}),
    ('message_role', {'message_id': 2}), ('message_role', {'message_id': '2'}),
    ('message_role', {'message_id': 70}),
]


@pytest.mark.parametrize('method,kwargs', CASES)
@pytest.mark.parametrize('content', ['raw', '', '   ', '\t\n', '\u00a0', '\0', '  \0tail', b'', b'   ', b'\0', b'blob', b'\xff', '[{"type":"text","text":"visible"}]'])
@pytest.mark.parametrize('role,active', [('user', 1), ('assistant', 1), ('tool', 1), ('user', 0)])
def test_complete_public_tail_selectors_match_original(cp, method, kwargs, content, role, active):
    with seed(cp, content, role, active) as conn:
        before = copy.deepcopy(helpers.wire(cp))
        expected = getattr(original(conn), method)('root', **kwargs)
        result = getattr(cp.repo, method)('root', **kwargs)
        assert result == expected
        assert type(result) is type(expected)
        assert helpers.wire(cp) == before and cp.commits == 0
        assert sum(path.endswith('/runtime/transcript/read') for path, _ in cp.requests) == 1
        assert len(cp.requests) == 2  # authority observation + one joined cut


@pytest.mark.parametrize('method,kwargs', CASES)
@pytest.mark.parametrize('sid', ['missing', 'other'])
def test_absent_and_foreign_session_rows(cp, method, kwargs, sid):
    with seed(cp) as conn:
        repo = AuroraMessages(replace(cp.ctx, read_only=True))
        assert getattr(repo, method)(sid, **kwargs) == getattr(original(conn), method)(sid, **kwargs)
        assert cp.commits == 0


@pytest.mark.parametrize('method,kwargs', [
    ('latest_row_id', {'role': 'tool'}), ('latest_row_id', {'offset': -1}),
    ('latest_row_id', {}), ('message_role', {'message_id': 2}),
    ('active_watermark', {}),
])
def test_argument_only_noops(cp, method, kwargs):
    with seed(cp) as conn:
        assert getattr(cp.repo, method)('', **kwargs) == getattr(original(conn), method)('', **kwargs)
    assert cp.requests == []


@pytest.mark.parametrize('reason', ['owner_mismatch', 'scope_not_provisioned', 'storage_unavailable', 'stale_epoch'])
@pytest.mark.parametrize('method,kwargs', CASES)
def test_read_failure_never_becomes_empty_or_local(cp, reason, method, kwargs):
    cp.read_reply = 409, {'detail': {'reason': reason}}
    with pytest.raises(PersistenceError):
        getattr(cp.repo, method)('root', **kwargs)
    assert len(cp.requests) == 2 and cp.commits == 0


@pytest.mark.parametrize('method,kwargs', CASES)
@pytest.mark.parametrize('reply', [(0, {}), (500, {}), (200, b'not-json')])
def test_unknown_read_outcomes_are_not_retried(cp, method, kwargs, reply):
    cp.read_reply = reply
    with pytest.raises(PersistenceError):
        getattr(cp.repo, method)('root', **kwargs)
    assert len(cp.requests) == 2 and cp.commits == 0
