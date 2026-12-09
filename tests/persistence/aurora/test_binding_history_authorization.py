"""Physical history authorization retains original claim and owner predicates."""
import json
import sqlite3
from contextlib import contextmanager

import pytest

from persistence.aurora._base import Context
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests.persistence.aurora import test_binding_legacy_scan_physical as scan
from tests.persistence.aurora import test_runtime_pending_ledger as pending

isolated_cp = pending.isolated_cp
cp = pending.cp
RULE = scan.RULE
_connect = sqlite3.connect


def row(**fields):
    return dict(id='sid', source='cli', user_id=None, session_key=None, chat_id=None,
                origin_json=None, profile_name='default') | fields


def snapshot(value=None, *, present=False, saved=None):
    return dict(session=row() if value is None else value, binding=dict(present=present, value=saved))


def authorize(cp, *, subject='uid:42', may_create=True, native_transport=None, readonly=False):
    try:
        return scan.binding(cp, readonly=readonly).authorize_history(session_id='sid', profile_id='/moved/profile',
            subject=subject, may_create=may_create, native_transport=native_transport, owner=RULE)
    except AuthorityRefusal as exc:
        return exc.reason
    except PersistenceError as exc:
        return 'error:'+type(exc).__name__


def test_unbound_history_is_authorized_without_claim_or_write(cp):
    cp.reply = snapshot()
    assert authorize(cp, readonly=True) is True
    assert cp.requests == [('/v1/coordination/runtime/sessions/history-authorization', {
        'install_id': 'a'*32, 'profile_home': '/fixture', 'session_id': 'sid'}, 'Bearer owned-fixture')]


@pytest.mark.parametrize('source', ['cli', 'gui', 'desktop', 'oneshot', 'tool', 'import', 'mobile', 'telegram', 'cron', '', None])
@pytest.mark.parametrize('user', [None, '', 'uid:42', 'uid:foreign', 'example-login:someone', 'nous:old-account'])
@pytest.mark.parametrize('native', [None, False, True])
def test_original_complete_authorization_oracle(cp, source, user, native):
    from persistence.authority.runtime import HistoryActor
    from tests._fixtures.persistence_sqlite.authority._binding_history import authorize_history_read
    value = row(source=source, user_id=user, profile_name=None)
    conn = _connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE sessions(id TEXT,source TEXT,user_id TEXT,session_key TEXT,chat_id TEXT,origin_json TEXT,profile_name TEXT)')
    conn.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT)')
    conn.execute('INSERT INTO sessions VALUES(?,?,?,?,?,?,?)', tuple(value.values()))
    class Oracle:
        profile_name = 'default'
        @contextmanager
        def _read_ctx(self):
            yield conn
    try:
        try:
            expected = authorize_history_read(Oracle(), HistoryActor('/moved/profile', 'uid:42', None, True), 'sid', native, RULE)
        except AuthorityRefusal as exc:
            expected = exc.reason
    finally:
        conn.close()
    cp.reply = snapshot(value)
    assert authorize(cp, native_transport=native) == expected
    assert len(cp.requests) == 1


@pytest.mark.parametrize('field', ['session_key', 'chat_id', 'origin_json'])
@pytest.mark.parametrize('value', ['', None, ' ', '\x00', '{}', '0'])
def test_routed_rows_never_become_import_history_even_with_binding(cp, field, value):
    cp.reply = snapshot(row(**{field: value}), present=True, saved=json.dumps(['old-home', 'uid:42']))
    assert authorize(cp, may_create=False, native_transport=False) is (not bool(value))


@pytest.mark.parametrize('saved', [None, '', 'not-json', 'null', '{}', '[]', '[1,"uid:42"]', '["old-home","foreign"]'])
def test_present_invalid_or_foreign_binding_refuses_even_native_owner(cp, saved):
    cp.reply = snapshot(present=True, saved=saved)
    assert authorize(cp, native_transport=True) == 'permission_denied'


def test_binding_names_owner_across_profile_move_and_does_not_require_creation(cp):
    cp.reply = snapshot(row(source='cron', user_id='foreign', profile_name='foreign-label'),
                        present=True, saved='["old-home","example-login:anyone"]')
    assert authorize(cp, may_create=False, native_transport=False) is True


@pytest.mark.parametrize('may_create', [False, True])
@pytest.mark.parametrize('native', [None, False, True])
def test_unstamped_native_claim_and_creation_gate(cp, may_create, native):
    cp.reply = snapshot()
    expected = True if may_create and native is not False else 'permission_denied'
    assert authorize(cp, may_create=may_create, native_transport=native) == expected


@pytest.mark.parametrize('location,stored', [('default', 'default'), ('named', 'alpha'), ('outside', 'default')])
@pytest.mark.parametrize('display', ['renamed-label', 'foreign-label'])
def test_native_claim_uses_physical_profile_home_not_display_label(cp, tmp_path, monkeypatch, location, stored, display):
    from persistence import ProfileScope
    from persistence.aurora.coordination_cp.transaction import Owner
    import hermes_constants

    root = tmp_path / 'root'
    home = {'default': root, 'named': root / 'profiles' / 'alpha', 'outside': tmp_path / 'moved'}[location]
    home.mkdir(parents=True)
    monkeypatch.setattr(hermes_constants, 'get_default_hermes_root', lambda: root)
    cp.ctx = Context(cp.transport, ProfileScope(home, display), True,
                     coordination_owner=Owner('a'*32, str(home)))
    cp.reply = snapshot(row(profile_name=stored, user_id='uid:42'))
    assert authorize(cp, native_transport=False, readonly=True) is True
    cp.reply = snapshot(row(profile_name='foreign-stamp', user_id='uid:42'))
    assert authorize(cp, native_transport=False, readonly=True) == 'permission_denied'
    assert len(cp.requests) == 2


def test_absent_session_returns_false_even_with_orphan_binding(cp):
    cp.reply = {'session': None, 'binding': {'present': True, 'value': '["x","foreign"]'}}
    assert authorize(cp, native_transport=False) is False


@pytest.mark.parametrize('patch', [dict(session={}), dict(session=row(id='other')), dict(session=row(user_id=False)),
    dict(binding={'present': False, 'value': 'hidden'}), dict(binding={'present': 1, 'value': None}),
    dict(binding={'present': True, 'value': False}), dict(extra=None)])
def test_malformed_snapshot_is_not_absence_or_authority(cp, patch):
    cp.reply = snapshot() | patch
    with pytest.raises(PersistenceError):
        scan.binding(cp).authorize_history(session_id='sid', profile_id='p', subject='s', may_create=True, owner=RULE)
    assert len(cp.requests) == 1


@pytest.mark.parametrize('http,reason', [(409, 'owner_mismatch'), (409, 'storage_unavailable'),
    (409, 'revision_conflict'), (503, 'storage_unavailable')])
def test_refusals_and_unknown_outcomes_never_retry_or_fallback(cp, http, reason):
    cp.status, cp.reply = http, {'detail': {'reason': reason}}
    with pytest.raises(PersistenceError):
        scan.binding(cp).authorize_history(session_id='sid', profile_id='p', subject='s', may_create=True, owner=RULE)
    assert len(cp.requests) == 1


def test_closed_graph_refuses_before_http(cp):
    repo = scan.binding(cp)
    repo._transaction.close()
    with pytest.raises(PersistenceError):
        repo.authorize_history(session_id='sid', profile_id='p', subject='s', may_create=True, owner=RULE)
    assert cp.requests == []


@pytest.mark.parametrize('sid', [7, True, None])
def test_malformed_identifier_is_never_stringified_into_another_session(cp, sid):
    cp.reply = snapshot(row(id=str(sid)))
    with pytest.raises(PersistenceError):
        scan.binding(cp).authorize_history(session_id=sid, profile_id='p', subject='uid:42', may_create=True, owner=RULE)
    assert len(cp.requests) == 1
    assert cp.requests[0][1]['session_id'] == sid
    assert type(cp.requests[0][1]['session_id']) is type(sid)


def test_dead_cp_cannot_touch_sqlite_or_home(cp, tmp_path, monkeypatch):
    def veto(*a, **kw):
        pytest.fail('SQLite forbidden including memory')
    monkeypatch.setattr(sqlite3, 'connect', veto)
    transport = pending.AuroraTransport(client=pending.ControlPlaneClient('http://127.0.0.1:4', token='fixture', timeout=0.2))
    ctx = Context(transport, cp.ctx.scope, True, coordination_owner=cp.ctx.coordination_owner)
    tx = GraphTransaction(CoordinationClient(transport, ctx.coordination_owner), read_only=True)
    before = sorted(tmp_path.rglob('*'))
    try:
        with pytest.raises(PersistenceError):
            CPBindings(tx, ctx).authorize_history(session_id='sid', profile_id='p', subject='s', may_create=True, owner=RULE)
        assert sorted(tmp_path.rglob('*')) == before
    finally:
        transport.close()
