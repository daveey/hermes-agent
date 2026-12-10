"""Physical public runtime state uses original raw receipts and atomic four-clock CAS."""
from __future__ import annotations

import copy
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from persistence import ProfileScope
from persistence.authority.runtime import mutation_receipt_key
from persistence.aurora._base import Context
from persistence.aurora._runtime import AuroraRuntime
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import AuthorityRefusal, FenceStale, PersistenceError, StaleFenceKind
from tests._fixtures.persistence_sqlite.authority import _runtime_ends as ends, _runtime_picks as picks, _runtime_retirement as retirement
from persistence.authority.metadata_keys import RETIRED_PREFIX, VIEWER_CLOSE_PREFIX
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE = sqlite3.connect
isolated_cp = pure.isolated_cp
owned_graph = helpers.owned_graph


@pytest.fixture
def cp(owned_graph, monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL', 'HERMES_AURORA_CP_URL', 'AURORA_CP_URL', 'HERMES_CP_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:4')
    owned_graph.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=1, instance_id='owner')]
    ctx = Context(owned_graph.remote.transport, ProfileScope(profile_dir=Path('/fixture'), name='renamed'),
                  False, coordination_owner=Owner('a'*32, '/fixture'))
    owned_graph.runtime = AuroraRuntime(ctx)
    owned_graph.ctx = ctx
    return owned_graph


def put(cp, key, value):
    cp.snapshot['authority']['receipts'].append(dict(key=key, value=value))


def raw(cp):
    return {r['key']: r['value'] for r in cp.snapshot['authority']['receipts']}


class Oracle:
    def __init__(self, state):
        self.conn = _SQLITE(':memory:')
        self.conn.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        self.conn.execute('CREATE TABLE runtime_epoch(singleton INTEGER PRIMARY KEY, epoch INTEGER, instance_id TEXT)')
        self.conn.executemany('INSERT INTO state_meta VALUES(?,?)', [(r['key'], r['value']) for r in state['authority']['receipts']])
        self.conn.executemany('INSERT INTO runtime_epoch VALUES(?,?,?)', [(r['singleton'], r['epoch'], r['instance_id']) for r in state['authority']['epochs']])
        self.conn.commit()

    @contextmanager
    def _read_ctx(self):
        yield self.conn

    def _execute_write(self, fn):
        with self.conn:
            return fn(self.conn)

    def get_meta(self, key):
        row = self.conn.execute('SELECT value FROM state_meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else None

    def rows(self):
        return dict(self.conn.execute('SELECT key,value FROM state_meta'))


def compare(cp, operation, oracle):
    holder = Oracle(cp.snapshot)
    try:
        expected = oracle(holder)
        actual = operation(cp.runtime)
        assert actual == expected
        assert raw(cp) == holder.rows()
        return actual
    finally:
        holder.conn.close()


@pytest.mark.parametrize('record', ['  {"literal": "TEXT 🌊", "nullable": null}  ', 'before\x00after', '\x00', '\\u0000'])
def test_public_viewer_close_literal_record_and_exact_delete(cp, record):
    compare(cp, lambda r: r.store_viewer_close(1, session_id='sid', record=record),
            lambda h: ends._persist_close(h, epoch=1, session_id='sid', record=record))
    compare(cp, lambda r: r.viewer_close('sid'), lambda h: ends.stored_close(h, 'sid'))
    assert cp.runtime.viewer_close('sid') == record
    compare(cp, lambda r: r.forget_viewer_close(1, session_id='sid', record='wrong'),
            lambda h: ends.forget_persisted_close(h, epoch=1, session_id='sid', record='wrong'))
    compare(cp, lambda r: r.forget_viewer_close(1, session_id='sid', record=record),
            lambda h: ends.forget_persisted_close(h, epoch=1, session_id='sid', record=record))
    assert cp.runtime.viewer_close('sid') is None


@pytest.mark.parametrize('session_id', ['before\x00after', '\x00', '\\u0000'])
def test_raw_receipt_key_preserves_suffix_identity_and_exact_cas(cp, session_id):
    for sid in ('before', session_id):
        compare(cp, lambda r: r.store_viewer_close(1, session_id=sid, record='value\x00'+sid),
                lambda h: ends._persist_close(h, epoch=1, session_id=sid, record='value\x00'+sid))
    compare(cp, lambda r: r.viewer_closes(), lambda h: sorted(ends.stored_closes(h)))
    compare(cp, lambda r: r.forget_viewer_close(1, session_id=session_id, record='value'),
            lambda h: ends.forget_persisted_close(h, epoch=1, session_id=session_id, record='value'))
    assert cp.runtime.viewer_close(session_id) == 'value\x00'+session_id


@pytest.mark.parametrize('kind', ['s', 's?'])
def test_byte_receipt_support_does_not_relax_postgres_text(kind):
    from persistence.aurora._worker_graph_rows import valid_value
    assert not valid_value('before\x00after', kind)
    assert not valid_value('\ud800', kind)


@pytest.mark.parametrize('value', [12, True, {}, [], b'bytes', '\ud800'])
def test_raw_receipt_string_kind_remains_strict(value):
    from persistence.aurora._worker_graph_rows import valid_value
    assert not valid_value(value, 'u')
    assert not valid_value(value, 'u?')


def test_viewer_list_unbounded_raw_namespace_and_order(cp):
    for n in reversed(range(503)):
        put(cp, VIEWER_CLOSE_PREFIX+f'{n:04}', f'raw{n}')
    cp.snapshot['metadata']['entries'].append(dict(key=VIEWER_CLOSE_PREFIX+'encoded', value='not raw'))
    assert cp.runtime.viewer_closes() == sorted((f'{n:04}', f'raw{n}') for n in range(503))
    assert cp.replaces == 0


def test_viewer_list_preserves_unescaped_sql_like_compatibility(cp):
    for key in ['GATEWAY.viewer_close.v1:UPPER', 'gateway.viewerXclose.v1:wild',
                'gateway.viewer\nclose.v1:newline', VIEWER_CLOSE_PREFIX+'normal',
                'gateway.viewerclose.v1:wrong', 'gateway.viewerXXclose.v1:wrong']:
        put(cp, key, 'literal')
    compare(cp, lambda r: r.viewer_closes(), lambda h: sorted(ends.stored_closes(h)))


def test_deferred_slot_exact_literal_cas_and_no_session_metadata(cp):
    stored = ' {"payload": {"model":"m"}, "nullable": null} '
    key = picks.DEFERRED_PICK_PREFIX+'sid'
    put(cp, key, stored)
    slot = cp.runtime.deferred_pick('sid')
    assert slot.stored == stored and slot.pick == json.loads(stored)
    assert cp.runtime.deferred_pick('missing') is None
    compare(cp, lambda r: r.replace_deferred_pick('sid', stored='wrong', pick={'payload': {'model': 'n'}}),
            lambda h: picks.replace_deferred_pick(h, 'sid', 'wrong', {'payload': {'model': 'n'}}))
    assert raw(cp)[key] == stored
    compare(cp, lambda r: r.mark_deferred_pick_asked('sid', stored=stored, confirm='confirm'),
            lambda h: picks.mark_deferred_pick_asked(h, 'sid', stored, 'confirm'))
    assert json.loads(raw(cp)[key])['awaiting_confirm'] == 'confirm'
    newer = raw(cp)[key]
    compare(cp, lambda r: r.forget_deferred_pick('sid', stored=stored),
            lambda h: picks.forget_deferred_pick(h, 'sid', stored))
    assert raw(cp)[key] == newer
    compare(cp, lambda r: r.forget_deferred_pick('sid', stored=newer),
            lambda h: picks.forget_deferred_pick(h, 'sid', newer))
    assert key not in raw(cp)
    compare(cp, lambda r: r.replace_deferred_pick('missing', stored='old', pick={'a': 1}),
            lambda h: picks.replace_deferred_pick(h, 'missing', 'old', {'a': 1}))
    assert picks.DEFERRED_PICK_PREFIX+'missing' not in raw(cp)


@pytest.mark.parametrize('stored', ['bad json', '[]', 'null', '42'])
def test_mark_asked_validates_supplied_slot_even_if_not_current(cp, stored):
    with pytest.raises(AuthorityRefusal) as caught:
        cp.runtime.mark_deferred_pick_asked('missing', stored=stored, confirm='c')
    assert caught.value.reason == 'invalid_params'
    assert cp.replaces == 0


@pytest.mark.parametrize('value', ['0', 'false', 'null', '"no"', '"0x10"', '[]', '{}', '"1x"', '1', 'true', '-1', '1e300'])
def test_retirements_match_actual_sqlite_truth_and_presence(cp, value):
    put(cp, RETIRED_PREFIX+'sid', '{"expires":'+value+'}')
    put(cp, RETIRED_PREFIX+'bad', '{broken')
    put(cp, RETIRED_PREFIX+'json5', '{expires:1}')
    compare(cp, lambda r: r.retired_session('sid'), lambda h: retirement.retired_session(h, 'sid'))
    compare(cp, lambda r: r.retired_session('missing'), lambda h: retirement.retired_session(h, 'missing'))
    compare(cp, lambda r: r.expiring_retirements(['sid', 'bad', 'json5', 'missing', 'sid']),
            lambda h: retirement.expiring_retirements(h, ['sid', 'bad', 'json5', 'missing', 'sid']))
    assert cp.replaces == 0


@pytest.mark.parametrize('raw', ['{"expires":1}\x00tail', '{"expires":0}\x00tail',
                               '{"expires":1}\x00', '{"expires":"before\x00after"}'])
def test_retirement_json1_nul_termination_does_not_rewrite_stored_text(cp, raw):
    put(cp, RETIRED_PREFIX+'sid', raw)
    compare(cp, lambda r: r.expiring_retirements(['sid']),
            lambda h: retirement.expiring_retirements(h, ['sid']))
    assert cp.snapshot['authority']['receipts'][0]['value'] == raw
    assert cp.replaces == 0


def test_mutation_receipt_checks_key_not_payload_or_session_existence(cp):
    key, _ = mutation_receipt_key('u', 'deleted', 'r', operation='model', payload={}, expected_revision=0)
    put(cp, key, 'opaque invalid receipt remains evidence of existence')
    compare(cp, lambda r: r.has_mutation_receipt('u', 'deleted', 'r'),
            lambda h: retirement.has_mutation_receipt(h, 'u', 'deleted', 'r'))
    assert not cp.runtime.has_mutation_receipt('u', 'deleted', 'other')
    with pytest.raises(AuthorityRefusal):
        cp.runtime.has_mutation_receipt('', 'deleted', 'r')


@pytest.mark.parametrize('method', ['store', 'forget'])
def test_epoch_refusal_rolls_all_domains_back(cp, method):
    put(cp, VIEWER_CLOSE_PREFIX+'sid', 'old')
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(AuthorityRefusal) as caught:
        if method == 'store':
            cp.runtime.store_viewer_close(2, session_id='sid', record='new')
        else:
            cp.runtime.forget_viewer_close(2, session_id='sid', record='old')
    assert caught.value.reason == 'stale_epoch'
    assert isinstance(caught.value, FenceStale) and caught.value.kind == StaleFenceKind.STALE_EPOCH
    assert caught.value.entity == 'authority' and caught.value.entity_id == ''
    assert cp.snapshot == before and cp.replaces == 0


@pytest.mark.parametrize('domain', helpers.DOMAINS)
def test_cas_wait_rechecks_original_epoch_and_preserves_other_domain(cp, domain):
    def compete(state, body):
        if state.replaces == 1:
            state.snapshot['revisions'][domain] += 1
            state.snapshot['authority']['epochs'][0]['epoch'] = 2
            state.snapshot['metadata']['entries'].append(dict(key='concurrent', value='kept'))
    cp.before_replace = compete
    with pytest.raises(AuthorityRefusal) as caught:
        cp.runtime.store_viewer_close(1, session_id='sid', record='new')
    assert caught.value.reason == 'stale_epoch'
    assert VIEWER_CLOSE_PREFIX+'sid' not in raw(cp)
    assert cp.snapshot['metadata']['entries'] == [dict(key='concurrent', value='kept')]
    assert cp.reads == 2 and cp.replaces == 1


@pytest.mark.parametrize('reply', [(0, {}), (503, {}), (200, {}), (200, {'revisions': dict.fromkeys(helpers.DOMAINS, 99)}),
    (409, {'detail': {'reason': 'stale_epoch'}}), (409, {'detail': {'reason': 'owner_mismatch'}})])
def test_unknown_write_outcome_never_replays(cp, reply):
    cp.replace_reply = reply
    with pytest.raises(PersistenceError):
        cp.runtime.store_viewer_close(1, session_id='sid', record='new')
    assert cp.reads == 1 and cp.replaces == 1
    assert raw(cp)[VIEWER_CLOSE_PREFIX+'sid'] == 'new'


def test_competing_deferred_slot_is_not_overwritten_after_cas_wait(cp):
    key = picks.DEFERRED_PICK_PREFIX+'sid'
    put(cp, key, 'old')
    def compete(state, body):
        if state.replaces == 1:
            state.snapshot['revisions']['authority'] += 1
            state.snapshot['authority']['receipts'][0]['value'] = 'newer'
    cp.before_replace = compete
    cp.runtime.forget_deferred_pick('sid', stored='old')
    assert raw(cp)[key] == 'newer'
    assert cp.reads == 2


def test_readonly_refuses_state_writes_before_any_io(cp):
    ctx = Context(cp.ctx.transport, cp.ctx.scope, True, coordination_owner=cp.ctx.coordination_owner)
    repo = AuroraRuntime(ctx)
    for call in [lambda: repo.store_viewer_close(1, session_id='s', record='x'),
                 lambda: repo.forget_viewer_close(1, session_id='s', record='x'),
                 lambda: repo.forget_deferred_pick('s', stored='x'),
                 lambda: repo.replace_deferred_pick('s', stored='x', pick={}),
                 lambda: repo.mark_deferred_pick_asked('s', stored='{}', confirm='c')]:
        with pytest.raises(PersistenceError, match='read-only'):
            call()
    assert cp.requests == []
    put(cp, VIEWER_CLOSE_PREFIX+'s', 'value')
    assert repo.viewer_close('s') == 'value'


@pytest.mark.parametrize('reason', ['owner_mismatch', 'runtime_coordination_required'])
def test_owner_and_readiness_refusals_are_not_absence(cp, reason):
    cp.read_reply = (409, {'detail': {'reason': reason}})
    with pytest.raises(AuthorityRefusal) as caught:
        cp.runtime.viewer_close('missing')
    assert caught.value.reason == reason
    assert cp.reads == 1 and cp.replaces == 0


def test_dead_cp_no_local_paths_or_sqlite(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_CONTROL_PLANE_TOKEN', 'isolated-test')
    ctx = Context(AuroraTransport(base_url='http://127.0.0.1:4'), ProfileScope(profile_dir=tmp_path, name='default'),
                  False, coordination_owner=Owner('a'*32, str(tmp_path)))
    before = set(tmp_path.rglob('*'))
    with pytest.raises(PersistenceError):
        AuroraRuntime(ctx).store_viewer_close(1, session_id='s', record='x')
    assert set(tmp_path.rglob('*')) == before


@pytest.mark.parametrize('value', ['🌊', '\ud800', '\ud83c\udf0a', 'nul\u0000text'])
def test_deferred_payload_codec_matches_original_text(cp, value):
    key = picks.DEFERRED_PICK_PREFIX+'sid'
    put(cp, key, '{}')
    compare(cp, lambda r: r.replace_deferred_pick('sid', stored='{}', pick={'z': value, 'a': None}),
            lambda h: picks.replace_deferred_pick(h, 'sid', '{}', {'z': value, 'a': None}))
    assert cp.runtime.deferred_pick('sid').pick == json.loads(raw(cp)[key])


@pytest.mark.parametrize('epoch', [True, 0, -1, None, 1.0, 2])
def test_runtime_state_never_allocates_or_adopts_an_epoch(cp, epoch):
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(AuthorityRefusal) as caught:
        cp.runtime.store_viewer_close(epoch, session_id='s', record='x')
    assert caught.value.reason == 'stale_epoch'
    assert cp.snapshot == before and cp.replaces == 0
    cp.snapshot['authority']['epochs'] = []
    with pytest.raises(AuthorityRefusal) as caught:
        cp.runtime.store_viewer_close(1, session_id='s', record='x')
    assert caught.value.reason == 'stale_epoch'
    assert cp.snapshot['authority']['epochs'] == []


@pytest.mark.parametrize('domain', helpers.DOMAINS)
def test_successful_cas_retry_keeps_entire_concurrent_cut(cp, domain):
    def compete(state, body):
        if state.replaces == 1:
            state.snapshot['revisions'][domain] += 1
            state.snapshot['authority']['receipts'].append(dict(key='concurrent-raw', value='raw'))
            state.snapshot['metadata']['entries'].append(dict(key='concurrent-meta', value='encoded'))
    cp.before_replace = compete
    cp.runtime.store_viewer_close(1, session_id='s', record='x')
    assert raw(cp) == {'concurrent-raw': 'raw', VIEWER_CLOSE_PREFIX+'s': 'x'}
    assert cp.snapshot['metadata']['entries'] == [dict(key='concurrent-meta', value='encoded')]
    assert cp.reads == 2 and cp.replaces == 2
    assert cp.snapshot['revisions'] == {d: 2 if d == domain else 1 for d in helpers.DOMAINS}


def test_physical_owner_not_profile_label_and_no_legacy_session_api(cp, monkeypatch):
    original = cp.ctx.transport.request
    observed = []
    def request(method, path, **kwargs):
        assert path in ('/v1/coordination/worker-graph/pages', '/v1/coordination/worker-graph/page', '/v1/coordination/worker-graph/patch')
        body = kwargs['body']
        assert body['install_id'] == 'a'*32 and body['profile_home'] == '/fixture'
        assert 'profile_name' not in body and 'physical_owner' not in body
        observed.append(path)
        return original(method, path, **kwargs)
    monkeypatch.setattr(cp.ctx.transport, 'request', request)
    r = cp.runtime
    r.store_viewer_close(1, session_id='s', record='value')
    assert r.viewer_close('s') == 'value'
    assert r.viewer_closes() == [('s', 'value')]
    assert r.forget_viewer_close(1, session_id='s', record='value')
    r.forget_deferred_pick('s', stored='{}')
    r.replace_deferred_pick('s', stored='{}', pick={'model': 'm'})
    r.mark_deferred_pick_asked('s', stored='{}', confirm='c')
    assert r.deferred_pick('s') is None
    assert not r.retired_session('s')
    assert r.expiring_retirements(['s']) == set()
    assert not r.has_mutation_receipt('u', 's', 'r')
    assert observed.count('/v1/coordination/worker-graph/page') == 11 * len(helpers.TABLES)
    assert observed.count('/v1/coordination/worker-graph/pages') == 11
    assert observed.count('/v1/coordination/worker-graph/patch') == 5
