"""Original retirement selection and session projection share one fenced CP cut."""
import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence import ProfileScope
from persistence.authority.runtime import ApiGenerations, GenerationPick, GenerationRow, LocalGenerations, PinnedIdentity, RoomGenerations
from persistence.aurora._base import Context
from persistence.aurora._runtime import AuroraRuntime, _derive
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import AuthorityRefusal, PersistenceError
from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX
from persistence.sqlite.conversation._store.terminal import identity_key
from tests.persistence.aurora import test_runtime_deferred_acceptance as acceptance

owned_graph = acceptance.owned_graph
isolated_cp = acceptance.isolated_cp
PATH = '/v1/coordination/runtime/sessions/generation-row'


@pytest.fixture
def cp(owned_graph, monkeypatch):
    cp = owned_graph
    cp.ctx = Context(cp.remote.transport, ProfileScope(profile_dir=Path('/fixture'), name='renamed'), False,
                     coordination_owner=Owner('a'*32, '/fixture'))
    cp.runtime = AuroraRuntime(cp.ctx)
    cp.rows, cp.row_reads, cp.before_row = {}, [], None
    cp.reply = None
    original = cp.ctx.transport.request
    def request(method, path, **kwargs):
        if path == PATH:
            body = kwargs['body']
            cp.row_reads.append(copy.deepcopy(body))
            if cp.before_row:
                cp.before_row(cp)
            if cp.reply:
                status, result = cp.reply
                if status != 200:
                    raise AuthorityRefusal(result) from ControlPlaneError(result, status=status)
                return result
            if body['expected_revisions'] != cp.snapshot['revisions']:
                raise AuthorityRefusal('revision_conflict') from ControlPlaneError('conflict', status=409)
            return {'session': copy.deepcopy(cp.rows.get(body['session_id']))}
        return original(method, path, **kwargs)
    monkeypatch.setattr(cp.ctx.transport, 'request', request)
    # The BASE public method sees the same valid row, not a fixture 404.
    monkeypatch.setattr('persistence.aurora._sessions.AuroraSessions.get',
                        lambda self, sid: SimpleNamespace(**cp.rows[sid]) if sid in cp.rows else None)
    return cp


def put(cp, key, value='not JSON: presence alone retires'):
    acceptance.put(cp, key, value)


@pytest.mark.parametrize('chain', [ApiGenerations('api'), RoomGenerations(('p', 'room', 'member', 'gateway')),
                                   LocalGenerations('profile', 'principal', 'request')])
def test_all_real_generation_chains_skip_retired_and_project_original_row(cp, chain):
    derive = _derive(chain)
    for n in range(3):
        put(cp, RETIRED_PREFIX+derive(n))
    cp.rows[derive(3)] = {'title': None, 'source': 'cli', 'archived': True}
    before = copy.deepcopy(cp.snapshot)
    result = cp.runtime.first_generation(chain)
    assert result == GenerationPick(3, derive(3), GenerationRow(None, 'cli', True))
    assert cp.snapshot == before and cp.replaces == 0
    assert cp.row_reads == [{**cp.ctx.coordination_owner.wire(), 'session_id': derive(3), 'expected_revisions': before['revisions']}]


@pytest.mark.parametrize('value', ['', 'null', '{broken', '{"expires":false}', '{"expires":true}'])
def test_every_present_marker_is_retired_without_decoding(cp, value):
    chain = ApiGenerations('id')
    put(cp, RETIRED_PREFIX+'id', value)
    assert cp.runtime.first_generation(chain) == GenerationPick(1, _derive(chain)(1), None)


@pytest.mark.parametrize('pin', [PinnedIdentity('principal', 'request'), PinnedIdentity('raw\x00principal', 'raw\x00request')])
def test_exact_terminal_identity_keeps_retired_generation_without_target_read(cp, pin):
    put(cp, RETIRED_PREFIX+'id')
    put(cp, identity_key(pin.principal_id, 'id', pin.request_id), ' literal nullable raw TEXT ')
    assert cp.runtime.first_generation(ApiGenerations('id'), pinned=pin) == GenerationPick(0, 'id', None)
    assert cp.row_reads == [] and cp.replaces == 0


def test_other_identity_does_not_pin_and_start_is_honored(cp):
    chain = ApiGenerations('id')
    for n in range(4):
        put(cp, RETIRED_PREFIX+_derive(chain)(n))
    put(cp, identity_key('other', _derive(chain)(2), 'request'))
    assert cp.runtime.first_generation(chain, pinned=PinnedIdentity('p', 'request'), start=2) == GenerationPick(4, _derive(chain)(4), None)


@pytest.mark.parametrize('domain', ['metadata', 'authority', 'ledger', 'workers'])
def test_only_proven_conflict_reselects_with_new_retirement_cut(cp, domain):
    def competing(cp):
        if len(cp.row_reads) == 1:
            cp.snapshot['revisions'][domain] += 1
            put(cp, RETIRED_PREFIX+'id')
    cp.before_row = competing
    result = cp.runtime.first_generation(ApiGenerations('id'))
    assert result == GenerationPick(1, _derive(ApiGenerations('id'))(1), None)
    assert len(cp.row_reads) == 2 and cp.reads == 2 and cp.replaces == 0


@pytest.mark.parametrize('status,reason', [(409, 'owner_mismatch'), (409, 'storage_unavailable'), (422, 'revision_conflict'), (503, 'unknown')])
def test_unknown_unready_or_foreign_refusal_is_not_retried(cp, status, reason):
    cp.reply = status, reason
    refusal = None
    try:
        cp.runtime.first_generation(ApiGenerations('id'))
    except PersistenceError as exc:
        refusal = exc
    assert refusal is not None and len(cp.row_reads) == 1 and cp.reads == 1


@pytest.mark.parametrize('reply', [{}, {'session': []}, {'session': {'title': None, 'source': 'cli', 'archived': 1}},
    {'session': {'title': 1, 'source': None, 'archived': False}},
    {'session': {'title': None, 'source': 1, 'archived': False}}, {'session': None, 'extra': True}])
def test_malformed_reply_never_becomes_empty_success(cp, reply):
    cp.reply = 200, reply
    refusal = None
    try:
        cp.runtime.first_generation(ApiGenerations('id'))
    except PersistenceError as exc:
        refusal = exc
    assert refusal is not None and len(cp.row_reads) == cp.reads == 1


def test_readonly_and_exhausted_revisions_allocate_nothing(cp):
    cp.snapshot['revisions'] = dict.fromkeys(cp.snapshot['revisions'], 2**63-1)
    cp.runtime = AuroraRuntime(Context(cp.ctx.transport, cp.ctx.scope, True, coordination_owner=cp.ctx.coordination_owner))
    assert cp.runtime.first_generation(ApiGenerations('id')) == GenerationPick(0, 'id', None)
    assert cp.snapshot['authority']['epochs'] == [] and cp.replaces == 0


@pytest.mark.parametrize('retired,pinned,start', [(0, False, 0), (3, False, 0), (4, True, 2), (1, True, 0)])
def test_original_sqlite_generation_oracle(cp, retired, pinned, start):
    from contextlib import contextmanager
    from persistence.sqlite.authority._runtime_retirement import first_generation

    conn = acceptance._SQLITE(':memory:')
    conn.executescript('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT);'
                       'CREATE TABLE sessions(id TEXT PRIMARY KEY,title TEXT,source TEXT,archived INTEGER);')
    chain = ApiGenerations('oracle')
    derive = _derive(chain)
    for n in range(retired):
        put(cp, RETIRED_PREFIX+derive(n), '')
    pin = PinnedIdentity('p', 'r') if pinned else None
    if pin is not None:
        put(cp, identity_key(pin.principal_id, derive(start), pin.request_id), 'null')
    cp.rows[derive(retired)] = {'title': ' original 🌊 ', 'source': 'api', 'archived': False}
    conn.executemany('INSERT INTO state_meta VALUES(?,?)', [(r['key'], r['value']) for r in cp.snapshot['authority']['receipts']])
    conn.execute('INSERT INTO sessions VALUES(?,?,?,?)', (derive(retired), ' original 🌊 ', 'api', False))
    @contextmanager
    def read():
        yield conn
    try:
        generation, sid, row = first_generation(SimpleNamespace(_read_ctx=read), derive,
            pinned=(pin.principal_id, pin.request_id) if pin else None, start=start)
        expected = GenerationPick(generation, sid, GenerationRow(row[0], row[1], bool(row[2])) if row else None)
        assert cp.runtime.first_generation(chain, pinned=pin, start=start) == expected
    finally:
        conn.close()


def test_conflicts_are_bounded_and_never_write(cp):
    cp.reply = 409, 'revision_conflict'
    with pytest.raises(AuthorityRefusal):
        cp.runtime.first_generation(ApiGenerations('id'))
    assert len(cp.row_reads) == cp.reads == 4 and cp.replaces == 0


def test_dead_and_closed_cp_never_opens_sqlite_including_memory(cp):
    transport = AuroraTransport(base_url='http://127.0.0.1:4')
    cp.runtime = AuroraRuntime(Context(transport, cp.ctx.scope, False, coordination_owner=cp.ctx.coordination_owner))
    try:
        with pytest.raises(PersistenceError):
            cp.runtime.first_generation(ApiGenerations('id'))
    finally:
        transport.close()
    with pytest.raises(PersistenceError):
        cp.runtime.first_generation(ApiGenerations('id'))
