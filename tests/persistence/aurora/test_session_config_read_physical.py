"""Public model-config lookup reads literal original TEXT, not JSONB projection."""
import copy
from pathlib import Path

import pytest

from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._sessions import AuroraSessions
from persistence.core.errors import PersistenceError, StoreUnavailable
from tests._fixtures.persistence_sqlite.conversation._store import sessions as legacy
from tests.persistence.aurora import test_binding_original_cells as helpers

cp = helpers.cp
owned_graph = helpers.owned_graph
isolated_cp = helpers.isolated_cp
_SQLITE = helpers._SQLITE


def public(cp, readonly=False):
    original = cp.remote.transport.request
    def request(method,path,**kwargs):
        if method == 'GET' and path.startswith('/v1/sessions/'):
            from persistence.aurora._transport import quote
            for row in cp.sessions:
                if path == '/v1/sessions/' + quote(row['id']):
                    return dict(session=dict(id=row['id'],metadata=dict(model_config={'k':'projected'})))
            return None
        return original(method,path,**kwargs)
    cp.remote.transport.request = request
    ctx = cp.bindings._ctx
    return AuroraSessions(Context(ctx.transport, ProfileScope(profile_dir=Path('/fixture'), name='not-an-owner'),
        readonly, coordination_owner=ctx.coordination_owner))


@pytest.mark.parametrize('raw,key,expected', [
    ('{"k":null,"k":"last"}', 'k', 'last'),
    ('{"k":"first","k":null}', 'k', None),
    ('{"k":{"z":1,"a":"\\u0000"}}', 'k', {'z':1,'a':'\x00'}),
    ('{"k":9007199254740993}', 'k', 9007199254740993),
    ('{"nested":{"key":1},"nested.key":2}', 'nested.key', 2),
    ('{"k":false}', 'k', False),
    (None, 'k', 'default'), ('{bad', 'k', 'default'), ('[]', 'k', 'default'),
    ('null', 'k', 'default'), (' ', 'k', 'default'), ('{}', '', 'default'),
])
def test_public_original_config_tolerant_python_lookup_not_projection(cp, raw, key, expected, monkeypatch):
    sid = cp.sessions[0]['id']
    cp.sessions[0]['model_config'] = raw
    with _SQLITE(':memory:') as conn, monkeypatch.context() as patch:
        conn.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,model_config TEXT)')
        conn.execute('INSERT INTO sessions VALUES(?,?)', (sid,raw))
        def get_session(holder, session_id):
            row = conn.execute('SELECT model_config FROM sessions WHERE id=?',(session_id,)).fetchone()
            return dict(model_config=row[0]) if row else None
        patch.setattr(legacy,'get_session',get_session)
        assert legacy.get_session_model_config_value(object(),sid,key,'default') == expected
    before = copy.deepcopy(cp.snapshot)
    sessions = public(cp, readonly=True)
    result = sessions.get_model_config_value(sid, key, 'default')
    assert result == expected
    if isinstance(expected, dict):
        assert isinstance(result, dict)
        assert list(result) == list(expected)
    assert cp.original_target == sid and cp.reads == 1 and cp.replaces == 0
    assert cp.snapshot == before


def test_public_config_missing_session_is_default_not_another_rows_value(cp):
    cp.sessions[0]['model_config'] = '{"k":"foreign"}'
    assert public(cp).get_model_config_value('absent', 'k', 'default') == 'default'
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('response', [dict(sessions=[],messages=[],receipts=[]),
    dict(sessions='bad',messages=[],receipts=[]), {},
    dict(sessions=[],messages=[],receipts=[],extra=True)])
def test_malformed_cut_fails_closed_except_valid_absent_session(cp, response):
    cp.original_override = response
    if response == dict(sessions=[],messages=[],receipts=[]):
        assert public(cp).get_model_config_value('absent','k','default') == 'default'
    else:
        with pytest.raises(PersistenceError):
            public(cp).get_model_config_value('absent','k','default')
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('status,reason', [(409,'not_ready'),(409,'owner_mismatch'),(503,'unavailable')])
def test_error_never_uses_projected_get_or_fallback(cp, status, reason):
    cp.read_reply = (status, {'detail':{'reason':reason}})
    with pytest.raises(PersistenceError):
        public(cp).get_model_config_value('absent','k','default')
    assert cp.reads == 1 and cp.replaces == 0


def test_dead_cp_does_not_open_sqlite_or_retry(cp, monkeypatch):
    calls = []
    def dead(method,path,**kwargs):
        calls.append(path)
        raise StoreUnavailable('dead CP')
    monkeypatch.setattr(cp.remote.transport,'request',dead)
    with pytest.raises(StoreUnavailable):
        public(cp).get_model_config_value('session','k','default')
    assert calls == [helpers.PATH]
