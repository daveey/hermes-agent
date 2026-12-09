"""Whole public row and lineage consumers over an owned original-record HTTP cut."""
import copy
import json
import sqlite3
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.persistence.aurora.conditional_peer import missing_conditional

from hermes_cli.control_plane import ControlPlaneClient
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._lineage import AuroraLineage
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PersistenceError, StoreUnavailable
from tests._fixtures.persistence_sqlite.conversation._store.compression import get_compression_lineage
from tests.persistence.aurora import test_session_identity_physical as identity
from tests.persistence.aurora.test_binding_original_cells import tagged

_SQLITE = sqlite3.connect
PATH = '/v1/coordination/runtime/sessions/original-cells/records/read'
COLUMNS = (
    'id', 'runtime_revision', 'runtime_generation', 'source', 'created_source', 'user_id', 'session_key', 'chat_id',
    'chat_type', 'thread_id', 'display_name', 'origin_json', 'expiry_finalized', 'model', 'model_config',
    'system_prompt', 'system_prompt_hash', 'parent_session_id', 'started_at', 'ended_at', 'end_reason',
    'message_count', 'tool_call_count', 'input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens',
    'reasoning_tokens', 'cwd', 'git_branch', 'git_repo_root', 'git_metadata_generation', 'billing_provider',
    'billing_base_url', 'billing_mode', 'estimated_cost_usd', 'actual_cost_usd', 'cost_status', 'cost_source',
    'pricing_version', 'title', 'title_source', 'last_activity_at', 'last_activity_description',
    'last_activity_provenance', 'api_call_count', 'handoff_state', 'handoff_platform', 'handoff_error',
    'compression_failure_cooldown_until', 'compression_failure_error', 'compression_fallback_streak',
    'compression_ineffective_count', 'compression_recovery_deadline', 'compression_overload_streak', 'profile_name',
    'transport_profile', 'rewind_count', 'archived', 'auto_archived', 'pinned', 'hidden', 'last_read_at',
    'tool_names', 'transcript_revision', 'prompt_cache_clock',
)


def row(sid, order=1, **changes):
    return dict.fromkeys(COLUMNS) | dict(id=sid, source_row_order=order, source='cli', started_at=1700000000.,
        message_count=0, archived=0, hidden=0) | changes


def wire(rows):
    return dict(sessions=[{key: tagged(value) for key, value in item.items()} for item in rows],
                messages=[], receipts=[], routing=[])


@pytest.fixture
def cp(tmp_path, monkeypatch):
    for alias in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(alias, 'http://127.0.0.1:4')
    state = SimpleNamespace(rows=[row('sid')], requests=[], reply=None, override=None)
    home = tmp_path / 'owner'

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if missing_conditional(self, body, state):
                return
            state.requests.append((self.path, body))
            assert self.headers['Authorization'] == 'Bearer fixture-token'
            assert self.path == PATH or (state.reply == (409, {'detail': {'reason': 'storage_unavailable'}})
                                         and self.path == PATH.removesuffix('read')+'pages/read')
            assert body.keys() == {'install_id', 'profile_home', 'session_id'}
            assert body['install_id'] == 'b'*32 and body['profile_home'] == str(home)
            status, payload = state.reply or (200, state.override if state.override is not None else wire(state.rows))
            if status == 0:
                self.close_connection = True
                return
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
    thread.start()
    transport = AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}', token='fixture-token'))
    state.ctx = Context(transport, ProfileScope(profile_dir=home, name='not-the-owner'), False,
                        coordination_owner=Owner('b'*32, str(home)))
    def no_sqlite(*args, **kwargs):
        pytest.fail('Runtime SQLite connect, including memory')
    monkeypatch.setattr(sqlite3, 'connect', no_sqlite)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', no_sqlite)
    try:
        yield state
    finally:
        transport.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def list_oracle(item):
    with _SQLITE(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,source,title,started_at,ended_at,message_count,model,hidden,archived)')
        keys = ('id','source','title','started_at','ended_at','message_count','model','hidden','archived')
        conn.execute('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?)', tuple(item[key] for key in keys))
        raw = dict(conn.execute('SELECT * FROM sessions').fetchone())
    from persistence.conversation.sessions import SessionListRow
    return SessionListRow(session_id=raw['id'], source=raw['source'] or '', title=raw['title'],
        started_at=float(raw['started_at'] or 0.), ended_at=raw['ended_at'], message_count=raw['message_count'],
        model=raw['model'], hidden=bool(raw['hidden']), archived=bool(raw['archived']))


@pytest.mark.parametrize('changes', [dict(), dict(source='',title='',model='',started_at=None,ended_at='not-an-epoch'),
    dict(source=None,title='雪\x00 title',started_at='1700000000.125',message_count=None,hidden='0',archived=b'0'),
    dict(source=b'cli',title=b'raw',model=b'model',started_at=-1.,message_count='0002'),
    dict(profile_name='different-label',system_prompt_hash='not-needed',tool_names=b'broken',
         model_config=b'not-JSON',origin_json='{bad',runtime_revision='bad',hidden=-1,archived=2)])
def test_list_row_uses_full_original_cells_without_prompt_or_projection(cp, changes):
    cp.rows = [row('sid', **changes)]
    expected = list_oracle(cp.rows[0])
    actual = AuroraSessions(cp.ctx).list_row('sid')
    assert actual == expected
    assert cp.requests == [(PATH, dict(install_id='b'*32,profile_home=str(cp.ctx.scope.profile_dir),session_id='sid'))]


def test_physical_owner_and_exact_route_cannot_be_replaced_by_profile_label(cp, monkeypatch):
    requests = []
    def request(method, path, **kwargs):
        requests.append((method,path,kwargs['body']))
        return wire(cp.rows)
    monkeypatch.setattr(cp.ctx.transport, 'request', request)
    assert AuroraSessions(cp.ctx).list_row('sid') == list_oracle(cp.rows[0])
    assert requests == [('POST',PATH,dict(install_id='b'*32,profile_home=str(cp.ctx.scope.profile_dir),session_id='sid'))]


def test_list_row_readonly_fresh_absence_and_exact_id(cp):
    repo = AuroraSessions(replace(cp.ctx, read_only=True))
    assert repo.list_row('absent') is None
    assert repo.list_row('si') is None
    cp.rows[0]['title'] = 'first'
    assert repo.list_row('sid').title == 'first'
    cp.rows[0]['title'] = 'second'
    assert repo.list_row('sid').title == 'second'
    cp.rows = []
    assert repo.list_row('sid') is None
    assert len(cp.requests) == 5


@pytest.mark.parametrize('ids', [('z-child','a-child'),('a-child','z-child')])
@pytest.mark.parametrize('requested', ['root','a-child','z-child','missing'])
def test_lineage_retains_physical_row_order_on_epoch_ties(cp, ids, requested):
    cp.rows = [row('root', -8, end_reason='compression')]
    cp.rows += [row(sid, i, parent_session_id='root', started_at=1700000001.) for i,sid in enumerate(ids)]
    with identity.oracle(SimpleNamespace(sessions=[{key: item[key] for key in identity.original.row('')}
                                                  for item in cp.rows], messages=[])) as holder:
        expected = tuple(get_compression_lineage(holder, requested))
    assert AuroraLineage(cp.ctx).lineage(requested) == expected
    assert len(cp.requests) == 1


@pytest.mark.parametrize('changes', [dict(source='tool'),dict(model_config='{"_branched_from":"root"}'),
    dict(model_config='{"_delegate_from":"root"}'),dict(model_config='{"_reset_from":"root"}'),
    dict(model_config='{"_branched_from":"wrong","_branched_from":"root"}'),dict(model_config='{bad'),
    dict(parent_session_id=None),dict(source='subagent'),dict(source='kanban'),dict(source='cron')])
def test_lineage_uses_actual_compression_predicate_not_projected_policy(cp, changes):
    cp.rows = [row('root', 1, end_reason='compression'),row('child', 2, parent_session_id='root') | changes]
    with identity.oracle(SimpleNamespace(sessions=[{key: item[key] for key in identity.original.row('')}
                                                  for item in cp.rows], messages=[])) as holder:
        expected = tuple(get_compression_lineage(holder, 'child'))
    assert AuroraLineage(cp.ctx).lineage('child') == expected
    assert len(cp.requests) == 1


def test_lineage_sorts_wire_rows_by_source_rowid_before_epoch_tiebreak(cp):
    cp.rows = [row('root', -9, end_reason='compression'),
               row('z-first', -3, parent_session_id='root'),
               row('a-later', 20, parent_session_id='root')]
    cp.override = wire(list(reversed(cp.rows)))
    assert AuroraLineage(cp.ctx).lineage('root') == ('root', 'z-first')
    assert len(cp.requests) == 1


@pytest.mark.parametrize('started', [None, -1, 1700000000., '1700000000', b'epoch'])
def test_lineage_sqlite_scalar_sort_classes_and_earlier_nonchild(cp, started):
    cp.rows = [row('root', 1, end_reason='compression'),
               row('fork', 2, parent_session_id='root', started_at=None, source='tool'),
               row('mixed', 3, parent_session_id='root', started_at=started),
               row('real', 4, parent_session_id='root', started_at=1700000000.5)]
    with identity.oracle(SimpleNamespace(sessions=[{key: item[key] for key in identity.original.row('')}
                                                  for item in cp.rows], messages=[])) as holder:
        expected = tuple(get_compression_lineage(holder, 'root'))
    assert AuroraLineage(cp.ctx).lineage('root') == expected
    assert len(cp.requests) == 1


def test_lineage_cycle_and_long_chain_are_finite_without_invented_hop_cap(cp):
    cp.rows = [row(f's-{i}', i, parent_session_id=f's-{i-1}', end_reason='compression') for i in range(125)]
    cp.rows[0]['parent_session_id'] = 's-124'
    with identity.oracle(SimpleNamespace(sessions=[{key: item[key] for key in identity.original.row('')}
                                                  for item in cp.rows], messages=[])) as holder:
        expected = tuple(get_compression_lineage(holder, 's-124'))
    assert AuroraLineage(cp.ctx).lineage('s-124') == expected
    assert len(cp.requests) == 1


@pytest.mark.parametrize('damage', ['root','root_extra','sessions_type','messages_type','receipts_type','routing_type',
    'sessions_limit','messages_limit','receipts_limit','routing_limit','row_type'])
def test_full_record_envelope_shape_and_budgets_are_fail_closed(cp, damage):
    value = wire(cp.rows)
    if damage == 'root':
        value = None
    elif damage == 'root_extra':
        value['extra'] = []
    elif damage.endswith('_type'):
        key = damage.removesuffix('_type')
        if key == 'row':
            value['sessions'] = [None]
        else:
            value[key] = {}
    else:
        key = damage.removesuffix('_limit')
        value[key] = [None] * (100001 if key == 'messages' else 10001)
    cp.reply = 200, value
    with pytest.raises(PersistenceError):
        AuroraSessions(cp.ctx).list_row('sid')
    assert len(cp.requests) == 1


@pytest.mark.parametrize('verb', ['list_row','lineage'])
@pytest.mark.parametrize('reply', [(409,{'detail':{'reason':'storage_unavailable'}}),
    (409,{'detail':{'reason':'owner_mismatch'}}),(503,{'detail':'dead'}),(0,{})])
def test_public_readiness_owner_and_unknown_never_fallback_or_replay(cp, verb, reply):
    cp.reply = reply
    repo = AuroraSessions(cp.ctx) if verb == 'list_row' else AuroraLineage(cp.ctx)
    with pytest.raises(PersistenceError):
        getattr(repo, verb)('sid')
    # A definitive storage refusal negotiates expansion once, never replays
    # an unknown outcome and never falls back to a projection/local store.
    assert len(cp.requests) == (2 if reply == (409, {'detail': {'reason': 'storage_unavailable'}}) else 1)


@pytest.mark.parametrize('verb', ['list_row','lineage'])
def test_dead_cp_never_touches_sqlite_or_projection(cp, monkeypatch, verb):
    calls = []
    def dead(method, path, **kwargs):
        calls.append(path)
        raise StoreUnavailable('dead CP')
    monkeypatch.setattr(cp.ctx.transport, 'request', dead)
    repo = AuroraSessions(cp.ctx) if verb == 'list_row' else AuroraLineage(cp.ctx)
    with pytest.raises(StoreUnavailable):
        getattr(repo, verb)('sid')
    assert calls == [PATH]


@pytest.mark.parametrize('damage', ['missing','extra','duplicate_id','duplicate_order','order_tag','order_range','id_tag','cell'])
@pytest.mark.parametrize('verb', ['list_row','lineage'])
def test_malformed_full_records_refuse_not_empty(cp, damage, verb):
    value = wire(cp.rows)
    item = value['sessions'][0]
    mutations = {
        'missing': lambda: item.pop('cwd'),
        'extra': lambda: item.update(unknown=tagged('value')),
        'duplicate_id': lambda: value['sessions'].append(copy.deepcopy(item) | dict(source_row_order=tagged(2))),
        'duplicate_order': lambda: value['sessions'].append(copy.deepcopy(item) | dict(id=tagged('other'))),
        'order_tag': lambda: item.update(source_row_order=tagged('1')),
        'order_range': lambda: item.update(source_row_order=['integer',str(2**63)]),
        'id_tag': lambda: item.update(id=tagged(1)),
        'cell': lambda: item.update(cwd=['real','0.0']),
    }
    mutations[damage]()
    cp.override = value
    repo = AuroraSessions(cp.ctx) if verb == 'list_row' else AuroraLineage(cp.ctx)
    with pytest.raises(PersistenceError):
        getattr(repo, verb)('sid')
    assert len(cp.requests) == 1
