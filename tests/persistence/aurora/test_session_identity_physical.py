"""Public identity and lineage over original owner cells; actual SQLite oracles."""
import copy
import sqlite3
from contextlib import contextmanager
from dataclasses import replace

import pytest

from persistence.aurora._lineage import AuroraLineage
from persistence.aurora._sessions import AuroraSessions
from persistence.core.errors import PersistenceError, StoreUnavailable
from tests._fixtures.persistence_sqlite.conversation._store import compression, core, messages, sessions
from tests.persistence.aurora import test_binding_original_cells as original

original_cp = original.cp


@pytest.fixture
def cp(original_cp, monkeypatch):
    from tests.persistence.aurora import listing_wire
    state = original_cp
    prior = state.remote.transport.request
    def request(method, path, **kwargs):
        if path == listing_wire.METADATA_PATH:
            # Exercise the existing transport's refusal/owner checks, but never
            # send the prefix as an exact target or materialize message bodies.
            result = prior(method, original.PATH, body={
                **{k: kwargs['body'][k] for k in ('install_id', 'profile_home')}, 'session_id': ''})
            if state.read_reply is not None:
                return result
            return listing_wire.respond(path, kwargs['body'], result)
        return prior(method, path, **kwargs)
    monkeypatch.setattr(state.remote.transport, 'request', request)
    return state
owned_graph = original.owned_graph
isolated_cp = original.isolated_cp


class Oracle:
    def __init__(self, conn):
        self.conn = conn

    def flush_for_read(self):
        return None

    def _read_one(self, sql, params=()):
        return self.conn.execute(sql, params).fetchone()

    def _read_all(self, sql, params=()):
        return self.conn.execute(sql, params).fetchall()

    @contextmanager
    def _read_ctx(self):
        yield self.conn


@contextmanager
def oracle(state):
    with original._SQLITE(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,parent_session_id TEXT,end_reason TEXT,'
                     'model_config TEXT,source TEXT,created_source TEXT,session_key TEXT,ended_at,'
                     'started_at,last_activity_at,system_prompt_hash TEXT,system_prompt TEXT,tool_names TEXT)')
        conn.execute('CREATE TABLE messages(session_id TEXT,timestamp)')
        conn.execute('CREATE INDEX idx_messages_session ON messages(session_id)')
        conn.execute('CREATE TABLE system_prompts(hash TEXT PRIMARY KEY,prompt TEXT)')
        columns = tuple(original.row(''))
        conn.executemany('INSERT INTO sessions('+','.join(columns)+') VALUES(?,?,?,?,?,?,?,?,?,?)',
                         [tuple(row[k] for k in columns) for row in state.sessions])
        conn.executemany('INSERT INTO messages VALUES(?,?)', [tuple(row.values()) for row in state.messages])
        yield Oracle(conn)


def public(state):
    return AuroraSessions(state.bindings._ctx), AuroraLineage(state.bindings._ctx)


def test_owner_identity_ignores_profile_label_and_projection_cache(cp, monkeypatch):
    sid = cp.sessions[0]['id']
    prior = cp.remote.transport.request
    calls = []
    def request(method, path, **kwargs):
        calls.append(path)
        if path != '/v1/coordination/runtime/sessions/listing/v2/metadata/page':
            raise AssertionError('Projected session must not serve physical identity')
        return prior(method, path, **kwargs)
    monkeypatch.setattr(cp.remote.transport, 'request', request)
    repo, _ = public(cp)
    before = copy.deepcopy(cp.snapshot)
    for target, expected in ((sid, True), ('absent', False), (sid, True)):
        try:
            actual = repo.owns_session(target)
        except AssertionError as exc:
            actual = str(exc)
        assert actual is expected
    assert cp.reads == 3 and cp.replaces == 0 and cp.snapshot == before
    assert calls == ['/v1/coordination/runtime/sessions/listing/v2/metadata/page']*3


@pytest.mark.parametrize('ids,prefix', [
    (['Abc'], 'a'), (['Abc', 'abc'], 'Abc'), (['Abc', 'abc'], 'a'),
    (['a_%\\tail', 'axy'], 'a_%\\'), (['Äbc', 'äxx'], 'Ä'),
    (['a\x00tail'], 'a\x00other'), (['a\x00tail', 'abc'], 'a\x00other'),
    (['a\x00tail', 'abc'], 'a'), (['a\x00tail'], 'a\x00tail'),
    (['one'], ''), ([], ''), (['one', 'two'], ''),
    (['abc'], 'absent'), (['a%tail', 'a_tail'], 'a%'),
])
def test_resolve_exact_or_unique_escaped_ascii_prefix(cp, ids, prefix):
    cp.sessions = [original.row(sid) for sid in ids]
    with oracle(cp) as holder:
        expected = sessions.resolve_session_id(holder, prefix)
    repo, _ = public(cp)
    assert repo.resolve_id(prefix) == expected
    assert cp.reads == 1 and cp.replaces == 0 and cp.original_target == ''


@pytest.mark.parametrize('source,parent,config', [
    (' tool ', 'parent', '{}'), ('tool', None, None), (' cli ', None, None),
    (None, None, None), ('api', 'parent', '{bad'), ('api', 'parent', '[]'),
    ('api', 'parent', '{"_branched_from":"parent"}'),
    ('api', 'parent', '{"_branched_from":"wrong"}'),
    ('api', None, '{"_delegate_from":false}'),
    ('api', '', '{"_delegate_from":"parent"}'),
    ('api', 'parent', '{"_reset_from":"parent"}'),
    ('api', 'parent', '{"_delegate_from":"parent","_delegate_from":"wrong"}'),
    ('api', 'parent', '{"_delegate_from":"wrong","_delegate_from":"parent"}'),
])
def test_declared_and_fork_use_original_last_duplicate_marker_and_parent(cp, source, parent, config):
    cp.sessions = [original.row('sid', source=source, parent_session_id=parent, model_config=config)]
    with oracle(cp) as holder:
        expected = sessions.declared_scope_identity(holder, 'sid')
        fork = messages.is_explicit_fork_child(holder, 'sid')
    repo, lineage = public(cp)
    value = repo.declared_scope_identity('sid')
    assert (value.is_fork_child, value.source) == expected
    assert lineage.is_fork_child('sid') is fork
    assert cp.reads == 2 and cp.replaces == 0


@pytest.mark.parametrize('source,created,parent_end,config', [
    ('cli', 'cli', 'compression', '{}'), ('kanban', 'cli', 'compression', '{}'),
    ('cli', 'kanban', 'compression', '{}'), ('tool', 'cli', 'compression', '{}'),
    ('subagent', 'cli', 'compression', '{}'), ('cron', 'cli', 'compression', '{}'),
    ('cli', 'cli', 'branched', '{}'), ('cli', 'cli', 'session_reset', '{}'),
    ('cli', 'cli', 'compression', '{"_branched_from":"root"}'),
    ('cli', 'cli', 'compression', '{"_delegate_from":"root"}'),
    ('cli', 'cli', 'compression', '{"_reset_from":"root"}'),
    ('cli', 'cli', 'compression', '{"_delegate_from":"old-parent"}'),
    ('cli', 'cli', 'compression', '{bad'),
    ('cli', 'cli', 'compression', '{"_branched_from":"root","_branched_from":null}'),
])
def test_resume_and_kanban_ownership_use_verified_original_ancestors_not_forward_projection(cp, source, created, parent_end, config):
    cp.sessions = [original.row('root', source='kanban', end_reason=parent_end),
        original.row('child', source=source, created_source=created, parent_session_id='root', model_config=config)]
    with oracle(cp) as holder:
        expected = tuple(messages._resume_lineage_ids(holder, 'child'))
        owned = core.is_kanban_owned_session(holder, 'child')
    repo, lineage = public(cp)
    assert lineage.resume_lineage_ids('child') == expected
    assert repo.is_kanban_owned('child') is owned
    assert cp.reads == 2 and cp.replaces == 0


@pytest.mark.parametrize('query', ['missing', '', 's-1019'])
def test_resume_cycle_bound_missing_and_empty_match_actual_oracle(cp, query):
    cp.sessions = [original.row(f's-{i}', parent_session_id=f's-{i-1}', end_reason='compression') for i in range(1020)]
    cp.sessions[0]['parent_session_id'] = 's-1019'
    cp.sessions += [original.row('', parent_session_id='s-1019')]
    with oracle(cp) as holder:
        expected = tuple(messages._resume_lineage_ids(holder, query))
    assert public(cp)[1].resume_lineage_ids(query) == expected
    assert cp.reads == 2


@pytest.mark.parametrize('query', ['root', 'missing', '', 'card_sess_root'])
def test_forward_chain_and_tip_use_original_compression_selection(cp, query):
    cp.sessions = [original.row(query, end_reason='compression'),
        original.row('old', parent_session_id=query, ended_at=1700000002., started_at=1700000000.000001),
        original.row('card_sess_child', parent_session_id=query, started_at=1700000000.000002)] if query not in ('missing','') else []
    with oracle(cp) as holder:
        expected = tuple(compression.get_compression_chain(holder, query))
        tip = compression.get_compression_tip(holder, query)
    _, lineage = public(cp)
    assert lineage.chain(query) == expected
    assert lineage.tip(query) == tip
    assert cp.reads == 2 and cp.replaces == 0


OPERATIONS = [('sessions','owns_session'), ('sessions','resolve_id'), ('sessions','declared_scope_identity'),
    ('sessions','is_kanban_owned'), ('lineage','chain'), ('lineage','tip'),
    ('lineage','resume_lineage_ids'), ('lineage','is_fork_child')]


@pytest.mark.parametrize('domain,verb', OPERATIONS)
@pytest.mark.parametrize('status,payload', [(409,{'detail':{'reason':'storage_unavailable'}}),
    (409,{'detail':{'reason':'owner_mismatch'}}), (503,{'detail':'dead CP'}), (0,b''), (200,{})])
def test_readiness_owner_unknown_outcomes_never_fallback_or_replay(cp, domain, verb, status, payload):
    cp.read_reply = status, payload
    repo, lineage = public(cp)
    with pytest.raises(PersistenceError):
        getattr(repo if domain == 'sessions' else lineage, verb)('absent')
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('domain,verb', OPERATIONS)
def test_dead_cp_has_no_sqlite_path_and_one_attempt(cp, domain, verb, monkeypatch):
    calls = []
    def dead(method, path, **kwargs):
        calls.append(path)
        raise StoreUnavailable('dead CP')
    monkeypatch.setattr(cp.remote.transport, 'request', dead)
    repo, lineage = public(cp)
    with pytest.raises(StoreUnavailable):
        getattr(repo if domain == 'sessions' else lineage, verb)('absent')
    assert calls == ['/v1/coordination/runtime/sessions/listing/v2/metadata/page']


def test_valid_absence_not_malformed_empty_or_duplicate_cut(cp):
    cp.sessions = []
    repo, lineage = public(cp)
    assert repo.declared_scope_identity('absent').source == ''
    assert repo.is_kanban_owned('absent') is False
    assert lineage.is_fork_child('absent') is False
    cp.sessions = [original.row('duplicate'), original.row('duplicate')]
    with pytest.raises(PersistenceError):
        repo.owns_session('duplicate')
    assert cp.reads == 4 and cp.replaces == 0


def test_readonly_identity_is_fresh_and_never_writes(cp):
    ctx = replace(cp.bindings._ctx, read_only=True)
    repo, lineage = AuroraSessions(ctx), AuroraLineage(ctx)
    cp.sessions = [original.row('root', end_reason='compression', source='kanban'),
                   original.row('child', parent_session_id='root')]
    before = copy.deepcopy(cp.snapshot)
    assert repo.owns_session('child')
    assert repo.resolve_id('chi') == 'child'
    assert repo.declared_scope_identity('child').source == 'cli'
    assert repo.is_kanban_owned('child')
    assert lineage.chain('root') == ('root', 'child')
    assert lineage.tip('root') == 'child'
    assert lineage.resume_lineage_ids('child') == ('root', 'child')
    assert not lineage.is_fork_child('child')
    cp.sessions[1]['model_config'] = '{"_branched_from":"root"}'
    assert lineage.is_fork_child('child')
    assert lineage.chain('root') == ('root',)
    assert not repo.is_kanban_owned('child')
    assert cp.reads == 11 and cp.replaces == 0 and cp.snapshot == before


def test_forward_bound_and_cycle_match_original_not_resume_bound(cp):
    cp.sessions = [original.row(f's-{i}', parent_session_id=f's-{i-1}', end_reason='compression') for i in range(1100)]
    cp.sessions[0]['parent_session_id'] = 's-1099'
    with oracle(cp) as holder:
        expected = tuple(compression.get_compression_chain(holder, 's-0'))
    assert len(expected) == 1001
    assert public(cp)[1].chain('s-0') == expected
    assert cp.reads == 2 and cp.replaces == 0


@pytest.mark.parametrize('boundary', [dict(source='tool'),
    dict(model_config='{"_branched_from":"root"}'), dict(model_config='{"_reset_from":"root"}')])
def test_middle_backward_boundary_keeps_foreign_conversation_kanban_ancestor_out(cp, boundary):
    cp.sessions = [original.row('root', source='kanban', end_reason='compression'),
        original.row('middle', parent_session_id='root', end_reason='compression', **boundary),
        original.row('tip', parent_session_id='middle')]
    with oracle(cp) as holder:
        expected = tuple(messages._resume_lineage_ids(holder, 'tip'))
        owned = core.is_kanban_owned_session(holder, 'tip')
    repo, lineage = public(cp)
    assert expected == ('middle', 'tip') and owned is False
    assert lineage.resume_lineage_ids('tip') == expected
    assert repo.is_kanban_owned('tip') is owned
    assert cp.reads == 2 and cp.replaces == 0


@pytest.mark.parametrize('config', ['{"_branched_from":"old-parent"}',
    '{"_branched_from":"root","_branched_from":null}',
    '{"_branched_from":null,"_branched_from":"root"}',
    '{"_reset_from":"root","_reset_from":null}',
    '{"_reset_from":null,"_reset_from":"root"}'])
def test_forward_json1_first_duplicate_differs_deliberately_from_backward_python_last(cp, config):
    cp.sessions = [original.row('root', end_reason='compression'),
        original.row('child', parent_session_id='root', model_config=config)]
    with oracle(cp) as holder:
        forward = tuple(compression.get_compression_chain(holder, 'root'))
        backward = tuple(messages._resume_lineage_ids(holder, 'child'))
    _, lineage = public(cp)
    assert lineage.chain('root') == forward
    assert lineage.resume_lineage_ids('child') == backward
    assert cp.reads == 2 and cp.replaces == 0


@pytest.mark.parametrize('mode', ['message', 'activity', 'start', 'id', 'continue'])
def test_original_forward_sibling_order_uses_message_activity_exact_epochs_and_id(cp, mode):
    first = original.row('a', parent_session_id='root', started_at=1700000000.)
    last = original.row('z', parent_session_id='root', started_at=1700000000.)
    first.update({'message': {}, 'activity': {'last_activity_at': 1700000000.000001},
                  'start': {'started_at': 1700000000.000001}, 'id': {},
                  'continue': {'end_reason': 'compression'}}[mode])
    cp.messages = [dict(session_id='a', timestamp=1700000000.000001)] if mode == 'message' else []
    cp.sessions = [original.row('root', end_reason='compression'), first, last]
    with oracle(cp) as holder:
        expected = tuple(compression.get_compression_chain(holder, 'root'))
    assert expected[-1] == ('z' if mode == 'id' else 'a')
    _, lineage = public(cp)
    assert lineage.chain('root') == expected
    assert lineage.tip('root') == expected[-1]
    assert cp.reads == 2 and cp.replaces == 0
