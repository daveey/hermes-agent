"""SessionStore partitions selected physical routes without rewriting source seals.

The physical repository is a test double here; authenticated CP/PG wire tests
qualify that repository separately. These tests exercise real SessionStore and
real auxiliary SQLite source triggers, not a replacement routing implementation.
"""
import copy
from dataclasses import FrozenInstanceError
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway.config import GatewayConfig
from gateway.session import SessionEntry, SessionStore
from gateway.session_selected_routing import SelectedRoute, SelectedRouting
from tests.persistence.aurora.legacy._local import LocalCoordination
from tests.persistence.aurora.legacy._routing import AuroraRouting
from persistence.core.errors import AuthorityRefusal, PersistenceError, StoreUnavailable
from persistence_assembly import Persistence, profile_scope
from tests.persistence.aurora import test_origin_source as helpers

retained = helpers.retained


@pytest.fixture
def mixed(retained):
    r = retained
    scope = str(r.local.home / 'sessions')
    # Real serializer before sealing: live display updates do not expand the
    # immutable origin object at their first CP publication.
    doc = json.loads(r.raw)
    doc['entry'] = SessionEntry.from_dict(doc['entry']).to_dict()
    r.raw = json.dumps(doc, indent=2)
    raw = json.dumps(doc['entry'], indent=2)
    def seed(conn):
        conn.execute('UPDATE state_meta SET value=? WHERE key=?', (r.raw, helpers.POLICY_PREFIX+r.sid))
        conn.execute('UPDATE gateway_routing SET scope=?,entry_json=?', (scope, raw))
    r.local.write(seed)
    # Source epoch is deliberately neither the label epoch nor the physical epoch.
    frozen = helpers.freeze(r)
    r.local.write(lambda conn: conn.execute('UPDATE runtime_epoch SET epoch=1717'))
    source = LocalCoordination(r.local.home, read_only=True)
    rows = {r.route: raw, 'unrelated-physical': '{"session_id":"foreign"}'}
    selected_calls = []
    failure = []
    def replace(entries, *, selected, epoch, routing_scope):
        selected_calls.append(copy.deepcopy((entries, selected, epoch, routing_scope)))
        assert epoch == 605 and routing_scope == scope
        assert selected == {r.sid: r.route}
        assert set(entries) <= {r.route}
        if failure and failure[0] == 'before':
            raise AuthorityRefusal('stale_epoch')
        rows.pop(r.route, None)
        rows.update(entries)
        if failure:
            raise StoreUnavailable('committed ACK discarded')
        return set()
    physical = SimpleNamespace(routing=SimpleNamespace(
        load_routing_entries=Mock(side_effect=lambda **kwargs: dict(rows)),
        replace_selected_routing_entries=Mock(side_effect=replace)),
        bindings=SimpleNamespace(retained_origin_view=Mock(return_value=SimpleNamespace(
            binding=SimpleNamespace(session_id=r.sid, route=r.route)))))
    selection = SelectedRouting(persistence=physical, epoch=605, source=source, owner=r.owner,
        routes=[SelectedRoute(r.sid, r.route, 7)], routing_scope=scope)
    local = SimpleNamespace(routing=AuroraRouting(r.local), sessions=SimpleNamespace(get=Mock(return_value=None)))
    pin = Persistence(profile_scope(home=r.local.home), read_only=False, bind=lambda: local, release=lambda: None)
    store = SessionStore(r.local.home / 'sessions', GatewayConfig(), selected_routing=selection)
    store._db = pin
    store._ensure_loaded()
    yield SimpleNamespace(r=r, store=store, pin=pin, physical=physical, selected=selection,
        rows=rows, calls=selected_calls, failure=failure, frozen=frozen, raw=raw, scope=scope)
    store.close_all_db_handles()
    pin.close()
    source.close()
    r.local.close()


def test_installed_valid_selection_opens_retained_source_and_closes_handles(mixed, monkeypatch):
    from gateway.session_selected_routing import open_selected_routing
    from persistence.aurora.coordination_cp.transaction import Owner
    from persistence.migrations.retained_coordination import RetainedCoordinationSource
    m = mixed
    m.physical.runtime = SimpleNamespace(current_epoch=lambda: 605)
    m.physical.close = Mock()
    monkeypatch.setattr('persistence_assembly.open_persistence', Mock(return_value=m.physical))
    monkeypatch.setattr('persistence_assembly.profile_scope', lambda: profile_scope(home=m.r.local.home))
    monkeypatch.setattr(Owner, 'existing', classmethod(lambda cls, root, scope: m.r.owner))
    config = GatewayConfig(sessions_dir=m.r.local.home / 'sessions', selected_routing=[
        dict(session_id=m.r.sid, session_key=m.r.route, source_epoch=7)])
    with open_selected_routing(config) as selected:
        assert selected is not None
        assert isinstance(selected.source, RetainedCoordinationSource)
        assert selected.source.read_only
        assert selected.epoch == 605
        assert set(selected.load()) == {m.r.route}
        m.physical.close.assert_not_called()
    m.physical.close.assert_called_once_with()
    with pytest.raises(StoreUnavailable, match='closed'):
        selected.source.read(lambda conn: None, default=None)


def source_rows(m):
    return m.r.local.read(lambda conn: [tuple(row) for row in conn.execute(
        'SELECT * FROM gateway_routing WHERE session_key=?', (m.r.route,))], default=None)


@pytest.mark.parametrize('fast', [False, True])
def test_live_selected_display_save_never_changes_frozen_local_shadow(mixed, fast):
    m = mixed
    before = source_rows(m)
    entry = m.store._entries[m.r.route]
    entry.input_tokens = 42
    entry.display_name = 'delivered'
    if fast:
        m.store._save_entry(m.r.route)
    else:
        m.store._save_entries()
    assert json.loads(m.rows[m.r.route])['input_tokens'] == 42
    assert m.rows['unrelated-physical'] == '{"session_id":"foreign"}'
    assert source_rows(m) == before
    assert helpers.source.read(m.r.local, m.r.owner, m.r.sid, 7) == m.frozen
    assert m.calls[-1][2] == 605
    assert m.r.local.read(lambda conn: conn.execute('SELECT epoch FROM runtime_epoch').fetchone()[0], default=None) == 1717
    assert m.store._persistence_for_key(m.r.route) is m.physical
    assert m.store._persistence_for_session_id(m.r.sid) is m.physical
    assert m.store._persistence_for_key('ordinary') is m.pin
    # Restart reloads current physical counters, not the frozen local shadow.
    m.store._loaded = False
    m.store._entries = {}
    m.store._ensure_loaded()
    assert m.store._entries[m.r.route].input_tokens == 42


def test_unrelated_local_full_and_fast_saves_remain_local(mixed):
    m = mixed
    data = m.store._entries[m.r.route].to_dict()
    data.update(session_key='ordinary', session_id='ordinary')
    m.store._entries['ordinary'] = SessionEntry.from_dict(data)
    before = source_rows(m)
    m.store._save_entries()
    assert 'ordinary' in m.pin.routing.load_routing_entries(routing_scope=m.scope)
    assert 'ordinary' not in m.rows
    calls = len(m.calls)
    m.store._entries['ordinary'].input_tokens = 13
    m.store._save_entry('ordinary')
    assert len(m.calls) == calls
    assert source_rows(m) == before
    assert json.loads(m.pin.routing.load_routing_entries(routing_scope=m.scope)['ordinary'])['input_tokens'] == 13


@pytest.mark.parametrize('fast', [False, True])
@pytest.mark.parametrize('failure', ['before', 'committed'])
def test_refusal_and_unknown_ack_publish_no_mirror_or_generation(mixed, fast, failure):
    m = mixed
    mirror = m.store.sessions_dir / 'sessions.json'
    mirror.write_text('{"sentinel":true}')
    before = source_rows(m)
    generation = m.store._persisted_routing_generation
    m.store._entries[m.r.route].input_tokens = 42
    m.failure[:] = [failure]
    with pytest.raises(PersistenceError):
        if fast:
            m.store._save_entry(m.r.route)
        else:
            m.store._save_entries()
    assert len(m.calls) == 1
    assert source_rows(m) == before
    assert mirror.read_text() == '{"sentinel":true}'
    assert m.store._persisted_routing_generation == generation
    assert m.store._fast_persisted_entries == {}
    assert json.loads(m.rows[m.r.route])['input_tokens'] == (42 if failure == 'committed' else 0)


@pytest.mark.parametrize('damage', ['missing', 'foreign', 'alias', 'unavailable'])
def test_failed_selected_reload_never_resurrects_source_or_mirror(mixed, damage):
    m = mixed
    if damage == 'missing': m.rows.pop(m.r.route)
    if damage == 'foreign': m.rows[m.r.route] = json.dumps(dict(session_id='foreign', session_key=m.r.route))
    if damage == 'alias': m.rows['alias'] = json.dumps(dict(session_id=m.r.sid, session_key='alias'))
    if damage == 'unavailable': m.physical.routing.load_routing_entries.side_effect = StoreUnavailable('offline')
    mirror = m.store.sessions_dir / 'sessions.json'
    mirror.write_text(json.dumps({m.r.route: json.loads(m.raw)}))
    m.store._loaded = False
    m.store._entries = {}
    with pytest.raises(PersistenceError): m.store._ensure_loaded()
    assert not m.store._loaded and m.store._entries == {}
    assert m.calls == []


@pytest.mark.parametrize('damage', ['identity', 'alias', 'security', 'boolean', 'missing_guard'])
@pytest.mark.parametrize('fast', [False, True])
def test_selected_invalid_candidate_refuses_before_any_publication(mixed, damage, fast):
    m = mixed
    data = m.store._entries[m.r.route].to_dict()
    key = m.r.route
    if damage == 'identity': data['session_id'] = 'foreign'
    if damage == 'alias':
        key = 'alias'
        data['session_key'] = key
        m.store._entries[key] = SessionEntry.from_dict(data)
    if damage == 'security': data['yolo_toggle'] = True
    if damage == 'boolean': data['input_tokens'] = True
    if damage == 'missing_guard':
        m.r.local.write(lambda conn: conn.execute('DROP TRIGGER retained_origin_gateway_routing_update_v1'))
    before = source_rows(m)
    with pytest.raises(PersistenceError):
        if fast:
            m.store._save_entry(key, entry_data=data)
        else:
            snapshot = m.store._routing_data_locked()
            snapshot[key] = data
            m.store._persist_routing_data(snapshot, m.store._next_routing_generation_locked())
    assert m.calls == [] and source_rows(m) == before
    assert m.store._persisted_routing_generation == 0


@pytest.mark.parametrize('damage', ['epoch_bool', 'epoch_zero', 'empty', 'duplicate_sid', 'duplicate_key',
    'empty_sid', 'null_key', 'nul_key', 'source_epoch', 'writable_source', 'owner', 'scope'])
def test_invalid_assembly_refuses_before_physical_reads(mixed, damage):
    from dataclasses import replace
    m = mixed
    args = dict(persistence=m.physical, epoch=605, source=m.selected.source, owner=m.r.owner,
        routes=[SelectedRoute(m.r.sid, m.r.route, 7)], routing_scope=m.scope)
    if damage == 'epoch_bool': args['epoch'] = True
    if damage == 'epoch_zero': args['epoch'] = 0
    if damage == 'empty': args['routes'] = []
    if damage == 'duplicate_sid': args['routes'] *= 2
    if damage == 'duplicate_key': args['routes'].append(SelectedRoute('foreign',m.r.route,7))
    if damage == 'empty_sid': args['routes'] = [SelectedRoute('',m.r.route,7)]
    if damage == 'null_key': args['routes'] = [SelectedRoute(m.r.sid,None,7)]
    if damage == 'nul_key': args['routes'] = [SelectedRoute(m.r.sid,'bad\x00key',7)]
    if damage == 'source_epoch': args['routes'] = [SelectedRoute(m.r.sid,m.r.route,True)]
    if damage == 'writable_source': args['source'] = m.r.local
    if damage == 'owner': args['owner'] = replace(m.r.owner, install_id='b'*32)
    if damage == 'scope': args['routing_scope'] = 'foreign'
    before = m.physical.bindings.retained_origin_view.call_count
    with pytest.raises(PersistenceError): SelectedRouting(**args)
    assert m.calls == []
    assert m.physical.bindings.retained_origin_view.call_count == before


@pytest.mark.parametrize('fast', [False, True])
def test_missing_local_index_never_turns_into_json_success(mixed, fast):
    m = mixed
    m.store._db = None
    m.store._entries[m.r.route].input_tokens = 42
    with pytest.raises(PersistenceError):
        if fast: m.store._save_entry(m.r.route)
        else: m.store._save_entries()
    assert m.calls == []
    assert m.store._persisted_routing_generation == 0
    assert not (m.store.sessions_dir / 'sessions.json').exists()


def test_binding_is_immutable_and_scope_is_exact(mixed):
    m = mixed
    with pytest.raises(FrozenInstanceError): m.selected.epoch = 1717
    with pytest.raises(TypeError): m.selected.selected[m.r.sid] = 'alias'
    with pytest.raises(AuthorityRefusal):
        SessionStore(m.store.sessions_dir / 'foreign', GatewayConfig(), selected_routing=m.selected)


def test_delayed_full_snapshot_keeps_newer_selected_fast_save(mixed):
    m = mixed
    data, generation = m.store._snapshot_routing_locked()
    m.store._entries[m.r.route].input_tokens = 42
    m.store._save_entry(m.r.route)
    m.store._persist_routing_data(data, generation)
    assert json.loads(m.rows[m.r.route])['input_tokens'] == 42
    assert json.loads((m.store.sessions_dir / 'sessions.json').read_text())[m.r.route]['input_tokens'] == 42


def test_five_selected_routes_share_one_physical_epoch_without_local_shadow_dml(mixed):
    from persistence.authority.bindings import local_session_id
    m = mixed
    specs = [SelectedRoute(m.r.sid, m.r.route, 7)]
    m.r.local.write(lambda conn: conn.execute('UPDATE runtime_epoch SET epoch=7'))
    for i in range(1, 5):
        sid = local_session_id(str(m.r.local.home), 'u', 'request-'+str(i))
        key = 'agent:main:local:dm:'+sid
        doc = json.loads(m.r.raw)
        doc.update(session_id=sid, request_id='request-'+str(i), route=key)
        doc['entry'].update(session_id=sid, session_key=key)
        doc['entry']['origin']['chat_id'] = sid
        raw = json.dumps(doc['entry'], indent=2)
        def seed(conn):
            conn.execute('INSERT INTO state_meta VALUES(?,?)', (helpers.POLICY_PREFIX+sid, json.dumps(doc, indent=2)))
            conn.execute('INSERT INTO binding_targets(session_id,owner_id,source,route,started_at) VALUES(?,?,?,?,1)', (sid,sid,'cli',key))
            conn.execute('INSERT INTO gateway_routing VALUES(?,?,?,1)', (m.scope,key,raw))
        m.r.local.write(seed)
        helpers.source.freeze(m.r.local, m.r.owner, sid, 7)
        m.rows[key] = raw
        specs.append(SelectedRoute(sid,key,7))
    m.r.local.write(lambda conn: conn.execute('UPDATE runtime_epoch SET epoch=1717'))
    selected = {route.session_id:route.session_key for route in specs}
    m.physical.bindings.retained_origin_view.side_effect = lambda sid, **kw: SimpleNamespace(
        binding=SimpleNamespace(session_id=sid, route=selected[sid]))
    def replace(entries, **kw):
        assert kw == dict(selected=selected, epoch=605, routing_scope=m.scope)
        assert set(entries) == set(selected.values())
        m.rows.update(entries)
        return set()
    m.physical.routing.replace_selected_routing_entries.side_effect = replace
    selection = SelectedRouting(persistence=m.physical, epoch=605, source=m.selected.source,
        owner=m.r.owner, routes=specs, routing_scope=m.scope)
    store = SessionStore(m.store.sessions_dir, GatewayConfig(), selected_routing=selection)
    store._db = m.pin
    store._ensure_loaded()
    before = m.r.local.read(lambda conn: [tuple(row) for row in conn.execute('SELECT * FROM gateway_routing ORDER BY session_key')], default=None)
    for i, route in enumerate(specs):
        store._entries[route.session_key].input_tokens = i+40
        assert store._routing_persistence_for_key(route.session_key) is m.physical
        assert store._persistence_for_session_id(route.session_id) is m.physical
    store._save_entries()
    assert [json.loads(m.rows[route.session_key])['input_tokens'] for route in specs] == list(range(40,45))
    assert m.r.local.read(lambda conn: [tuple(row) for row in conn.execute('SELECT * FROM gateway_routing ORDER BY session_key')], default=None) == before
    assert store._persistence_for_key('ordinary') is m.pin
    assert m.rows['unrelated-physical'] == '{"session_id":"foreign"}'
    store.close_all_db_handles()


def test_explicit_selected_removal_preserves_source_but_refuses_reconstruction(mixed):
    m = mixed
    before = source_rows(m)
    m.store._entries.pop(m.r.route)
    m.store._save_entries()
    assert m.r.route not in m.rows and source_rows(m) == before
    m.store._loaded = False
    with pytest.raises(PersistenceError): m.store._ensure_loaded()