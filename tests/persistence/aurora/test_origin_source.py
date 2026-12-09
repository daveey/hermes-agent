"""Durable source fences exercise existing auxiliary DML paths, not Python mocks."""
import json
import sqlite3
import threading
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from gateway.session_policy import LocalSessionPolicy
from persistence.authority.bindings import local_session_id
from tests.persistence.aurora.legacy._bindings import ensure_binding_tables
from tests.persistence.aurora.legacy._local import LocalCoordination
from persistence.aurora.coordination_cp import origin_source as source
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PersistenceError
from persistence.authority.metadata_keys import POLICY_PREFIX
from persistence.authority.metadata_keys import RETIRED_PREFIX


@pytest.fixture
def retained(tmp_path):
    local = LocalCoordination(tmp_path, read_only=False)
    owner = Owner('a' * 32, str(tmp_path))
    sid = local_session_id(str(tmp_path), 'u', 'r')
    route = 'agent:main:local:dm:' + sid
    policy = asdict(LocalSessionPolicy('cli', 'cli', '/workspace', 'm', (), '{}', '{}', '{"TERMINAL_CWD":"/workspace"}'))
    receipt = dict(profile_id=str(tmp_path), principal_id='u', request_id='r', session_id=sid,
        route=route, entry=dict(session_id=sid, session_key=route,
            created_at='2026-01-01T00:00:00+00:00', updated_at='2026-01-01T00:00:00+00:00',
            origin=dict(platform='local',chat_type='dm',chat_id=sid,user_id='u')), policy=policy)
    # Noncanonical whitespace is retained exactly; freeze never reserializes it.
    raw = json.dumps(receipt, indent=2)
    def setup(conn):
        ensure_binding_tables(conn)
        conn.execute("INSERT INTO runtime_epoch VALUES(1,7,'fixture')")
        conn.execute('INSERT INTO state_meta VALUES(?,?)', (POLICY_PREFIX + sid, raw))
        conn.execute('INSERT INTO binding_targets(session_id,owner_id,source,route,started_at) VALUES(?,?,?,?,1)',
            (sid, sid, 'cli', route))
        conn.execute("INSERT INTO gateway_routing VALUES('',?,?,1)", (route, json.dumps(receipt['entry'])))
    local.write(setup)
    return SimpleNamespace(local=local, owner=owner, sid=sid, route=route, raw=raw)


def freeze(r):
    return source.freeze(r.local, r.owner, r.sid, 7)


def test_retained_raw_closure_and_absence_survive_restart(retained):
    r = retained
    before = r.local.read(lambda c: c.execute('SELECT * FROM runtime_epoch').fetchall()[0][:], default=None)
    frozen = freeze(r)
    assert frozen.rows()['receipts'] == [dict(key=POLICY_PREFIX+r.sid, value=r.raw)]
    assert RETIRED_PREFIX + r.sid in frozen.rows()['keys']
    assert len(frozen.rows()['targets']) == len(frozen.rows()['routing']) == 1
    r.local.close()
    reopened = LocalCoordination(r.local.home, read_only=False)
    assert source.read(reopened, r.owner, r.sid, 7) == frozen
    assert source.freeze(reopened, r.owner, r.sid, 7) == frozen
    assert reopened.read(lambda c: c.execute('SELECT * FROM runtime_epoch').fetchall()[0][:], default=None) == before


@pytest.mark.parametrize('statement,args', [
    ('UPDATE state_meta SET value=? WHERE key=?', ('changed', 'policy')),
    ('DELETE FROM state_meta WHERE key=?', ('policy',)),
    ('INSERT INTO state_meta VALUES(?,?)', ('retired', '{}')),
    ('UPDATE state_meta SET key=? WHERE key=?', ('new', 'policy')),
    ('INSERT INTO coordination VALUES(\'state_meta\',?,?)', ('policy', '\"shadow\"')),
    ('UPDATE binding_targets SET title=? WHERE session_id=?', ('changed', 'sid')),
    ('DELETE FROM binding_targets WHERE session_id=?', ('sid',)),
    ('INSERT INTO binding_targets(session_id,owner_id,source,started_at) VALUES(?,?,\'cli\',1)', ('child', 'sid')),
    ('INSERT INTO binding_targets(session_id,owner_id,parent_session_id,source,started_at) VALUES(?,?,?,\'cli\',1)', ('child', 'foreign', 'sid')),
    ('UPDATE gateway_routing SET entry_json=? WHERE session_key=?', ('{}', 'route')),
    ('DELETE FROM gateway_routing', ()),
    ('INSERT INTO gateway_routing VALUES(\'other\',?,?,1)', ('route', '{}')),
    (f'DELETE FROM {source.TABLE}', ()),
    (f'UPDATE {source.TABLE} SET epoch=8', ()),
    (f'INSERT OR REPLACE INTO {source.TABLE} SELECT session_id,install_id,profile_home,99,route,keys_json,payload FROM {source.TABLE}', ()),
    ('INSERT OR REPLACE INTO state_meta VALUES(?,?)', ('policy', 'replacement')),
    ('INSERT INTO gateway_routing VALUES(\'other\',\'alias\',?,1)', ('alias_entry',)),
])
def test_preopened_legacy_writer_cannot_change_frozen_closure(retained, statement, args):
    r = retained
    # A real independent writer opened BEFORE trigger installation, as an old
    # gateway/worker can be. No shared LocalCoordination lock is available here.
    with sqlite3.connect(r.local.path) as stale:
        freeze(r)
        values = {'policy': POLICY_PREFIX+r.sid, 'retired': RETIRED_PREFIX+r.sid, 'sid': r.sid, 'route': r.route,
                  'alias_entry': json.dumps(dict(session_id=r.sid, session_key='alias'))}
        with pytest.raises(sqlite3.IntegrityError, match='retained origin'):
            stale.execute(statement, tuple(values.get(value, value) for value in args))
        stale.rollback()
    assert source.read(r.local, r.owner, r.sid, 7).rows()['receipts'][0]['value'] == r.raw


def test_unrelated_writers_remain_usable(retained):
    r = retained
    freeze(r)
    def write(c):
        c.execute("INSERT INTO state_meta VALUES('unrelated','1')")
        c.execute("INSERT INTO binding_targets(session_id,owner_id,source,started_at) VALUES('other','other','cli',1)")
        c.execute("INSERT INTO gateway_routing VALUES('','other','{}',1)")
        c.execute("UPDATE state_meta SET value='2' WHERE key='unrelated'")
    r.local.write(write)
    assert source.read(r.local, r.owner, r.sid, 7)


@pytest.mark.parametrize('damage', ['target','child','policy','lineage','shadow','route','identity','epoch','future','owner'])
def test_unqualified_source_never_gets_a_committed_fence(retained, damage):
    r = retained
    def damage_source(c):
        if damage == 'target': c.execute('DELETE FROM binding_targets')
        if damage == 'child':
            c.execute('INSERT INTO binding_targets(session_id,owner_id,source,started_at) VALUES(?,?,\'cli\',1)', ('child', r.sid))
        if damage in ('policy','lineage','identity'):
            doc = json.loads(r.raw)
            if damage == 'policy': doc['policy'] = {}
            if damage == 'lineage': doc['lineage'] = [r.sid, 'child']
            if damage == 'identity': doc['request_id'] = 'other'
            c.execute('UPDATE state_meta SET value=? WHERE key=?', (json.dumps(doc), POLICY_PREFIX+r.sid))
        if damage == 'shadow':
            c.execute('CREATE TABLE coordination(namespace TEXT,key TEXT,value TEXT,PRIMARY KEY(namespace,key))')
            c.execute('INSERT INTO coordination VALUES(\'state_meta\',?,?)', (POLICY_PREFIX+r.sid, '\"shadow\"'))
        if damage == 'route': c.execute("UPDATE gateway_routing SET entry_json='{}'")
    r.local.write(damage_source)
    with pytest.raises(PersistenceError):
        source.freeze(r.local, Owner('a'*32, '/other') if damage == 'owner' else r.owner, r.sid,
            6 if damage == 'epoch' else 8 if damage == 'future' else 7)
    assert not r.local.read(lambda c: source.table_exists(c, source.TABLE), default=False)


@pytest.mark.parametrize('derive', [False, True])
def test_missing_target_derivation_is_explicit_and_epoch_fenced(retained, derive):
    r = retained
    r.local.write(lambda c: c.execute('DELETE FROM binding_targets'))
    if not derive:
        with pytest.raises(PersistenceError):
            source.freeze(r.local, r.owner, r.sid, 7)
        return
    with pytest.raises(PersistenceError):
        source.freeze(r.local, r.owner, r.sid, 6, derive_target=True)
    assert r.local.read(lambda c: c.execute('SELECT count(*) FROM binding_targets').fetchone()[0], default=None) == 0
    frozen = source.freeze(r.local, r.owner, r.sid, 7, derive_target=True)
    target = frozen.rows()['targets'][0]
    assert target['session_id'] == target['owner_id'] == r.sid
    assert target['route'] == r.route and target['source'] == 'cli'
    assert target['started_at'] == 1767225600.0
    assert source.read(r.local, r.owner, r.sid, 7) == frozen


@pytest.mark.parametrize('damage', ['none', 'identity', 'two_scoped'])
def test_canonical_scope_preserves_both_source_rows(retained, damage):
    r = retained
    def setup(c):
        doc = json.loads(r.raw)['entry']
        if damage == 'identity': doc['origin']['user_id'] = 'foreign'
        c.execute('INSERT INTO gateway_routing VALUES(?,?,?,2)', ('/scoped/sessions', r.route, json.dumps(doc)))
        if damage == 'two_scoped':
            c.execute('INSERT INTO gateway_routing VALUES(?,?,?,2)', ('/other/sessions', r.route, json.dumps(doc)))
    r.local.write(setup)
    if damage != 'none':
        with pytest.raises(PersistenceError): freeze(r)
        return
    frozen = freeze(r)
    assert frozen.rows()['routing'][0]['scope'] == '/scoped/sessions'
    assert r.local.read(lambda c: c.execute('SELECT count(*) FROM gateway_routing').fetchone()[0], default=None) == 2
    assert source.read(r.local, r.owner, r.sid, 7) == frozen


def test_missing_trigger_is_not_trusted_export(retained):
    r = retained
    freeze(r)
    # Explicit operator DDL is not contained by triggers; re-observation detects
    # broken guards rather than trusting a durable marker's presence alone.
    r.local.write(lambda c: c.execute('DROP TRIGGER retained_origin_state_meta_update_v1'))
    with pytest.raises(PersistenceError): source.read(r.local, r.owner, r.sid, 7)


@pytest.mark.parametrize('fast', [False, True])
@pytest.mark.parametrize('mirror', [False, True])
def test_routing_refusal_never_publishes_mirror_or_generation(retained, tmp_path, fast, mirror):
    from gateway.session import SessionEntry, SessionStore
    from gateway.config import GatewayConfig
    from tests.persistence.aurora.legacy._routing import AuroraRouting
    from persistence_assembly import Persistence, profile_scope

    r = retained
    freeze(r)
    sessions = SessionStore.__new__(SessionStore)
    sessions.config = GatewayConfig()
    sessions._lock = threading.Lock()
    sessions.sessions_dir = tmp_path / 'sessions'
    sessions.sessions_dir.mkdir()
    sessions._db = Persistence(profile_scope(home=tmp_path), read_only=False,
        bind=lambda: SimpleNamespace(routing=AuroraRouting(r.local)), release=r.local.close)
    sessions._write_sessions_json = mirror
    sessions._routing_generation = 41
    sessions._persisted_routing_generation = 40
    sessions._entries = {r.route: SessionEntry.from_dict(json.loads(r.raw)['entry'])}
    sessions._fast_persisted_entries = {r.route: (40, json.dumps(json.loads(r.raw)['entry']))}
    sessions._save_sessions_json({'sentinel': 'unchanged'})
    path = sessions.sessions_dir / 'sessions.json'
    before = path.read_bytes()
    candidate = {**sessions._entries[r.route].to_dict(), 'last_prompt_tokens': 99}
    fast_before = dict(sessions._fast_persisted_entries)
    frozen_before = source.read(r.local, r.owner, r.sid, 7)

    with pytest.raises(PersistenceError):
        if fast:
            sessions._save_entry(r.route, entry_data=candidate)
        else:
            sessions._persist_routing_data({r.route: candidate}, 42)

    assert path.read_bytes() == before
    assert sessions._persisted_routing_generation == 40
    assert sessions._fast_persisted_entries == fast_before
    assert source.read(r.local, r.owner, r.sid, 7) == frozen_before
    sessions._db.close()