"""Explicit retained singleton export custody; never a constructor or restore grant.

The source fence commits BEFORE any remote publication. It has no automatic
unfreeze: an uncertain remote outcome must keep the source fenced. SQL triggers
fence old co-resident DML writers too, including whole-index routing saves.
No caller activates this helper; deploy coherent assembly before live use.
"""
from __future__ import annotations

import json
import math
from datetime import datetime
from dataclasses import dataclass
from typing import Never

from ...authority.bindings import local_session_id
from ...core.errors import AuthorityRefusal
from ...core.keys import profile_from_session_key_namespace
from ...gateway.routing import route_namespace
from persistence.authority.metadata_keys import BINDING_PREFIX
from persistence.authority.receipt_codec import binding_record
from persistence.authority.metadata_keys import POLICY_PREFIX
from persistence.authority.metadata_keys import LEGACY_PREFIX
from persistence.authority.metadata_keys import RETIRED_PREFIX, VIEWER_CLOSE_PREFIX
from persistence.gateway.route_fences import route_fence_key
from ...migrations.retained_coordination import table_exists
from .transaction import Owner
from .origin_routing import select as select_routes

TABLE = 'retained_origin_custody_v1'


def refuse() -> Never:
    raise AuthorityRefusal('storage_unavailable', field='retained_origin_custody')


def marker_keys(sid, route):
    return sorted({prefix + sid for prefix in (POLICY_PREFIX, BINDING_PREFIX, LEGACY_PREFIX,
        RETIRED_PREFIX, VIEWER_CLOSE_PREFIX)} | {route_fence_key(ns, sid) for ns in ('main', route_namespace(route))})


def binding_identity(binding):
    expected = dict(session_key=binding.route, user_id=binding.principal_id,
        chat_id=binding.legacy_session_id or binding.session_id)
    origin = binding.entry.get('origin')
    if (type(origin) is not dict or origin.get('platform') != 'local' or origin.get('chat_type') != 'dm'
            or origin.get('user_id') != expected['user_id'] or origin.get('chat_id') != expected['chat_id']):
        refuse()
    profile = profile_from_session_key_namespace(route_namespace(binding.route))
    if origin.get('profile') not in (None, '', profile):
        refuse()
    return expected


@dataclass(frozen=True)
class FrozenClosure:
    owner: Owner
    session_id: str
    epoch: int
    payload: str

    def rows(self):
        return json.loads(self.payload)


def _triggers():
    # OLD and NEW predicates prevent re-keying into OR away from protected rows.
    # No user values or callbacks are interpolated into SQL.
    tests = {
        'state_meta': lambda r: f"EXISTS(SELECT 1 FROM {TABLE} f,json_each(f.keys_json) k WHERE k.value={r}.key)",
        'coordination': lambda r: f"({r}.namespace='state_meta' AND EXISTS(SELECT 1 FROM {TABLE} f,json_each(f.keys_json) k WHERE k.value={r}.key))",
        'binding_targets': lambda r: f"EXISTS(SELECT 1 FROM {TABLE} f WHERE f.session_id={r}.session_id OR f.session_id={r}.owner_id OR f.session_id={r}.parent_session_id)",
        'gateway_routing': lambda r: f"EXISTS(SELECT 1 FROM {TABLE} f WHERE f.route={r}.session_key OR EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid({r}.entry_json) THEN {r}.entry_json ELSE '{{}}' END) j WHERE substr(j.key,1,10)='session_id' AND length(j.key)=10 AND j.value=f.session_id))",
    }
    result = {}
    for table, test in tests.items():
        for op, refs in [('INSERT', ('NEW',)), ('UPDATE', ('OLD', 'NEW')), ('DELETE', ('OLD',))]:
            name = f'retained_origin_{table}_{op.lower()}_v1'
            condition = ' OR '.join(test(ref) for ref in refs)
            result[name] = (f'CREATE TRIGGER {name} BEFORE {op} ON {table} WHEN {condition} '
                "BEGIN SELECT RAISE(ABORT,'retained origin source is fenced'); END")
    for op in ('UPDATE', 'DELETE'):
        name = f'retained_origin_marker_{op.lower()}_v1'
        result[name] = (f'CREATE TRIGGER {name} BEFORE {op} ON {TABLE} '
            "BEGIN SELECT RAISE(ABORT,'retained origin custody is immutable'); END")
    # REPLACE deletes do not fire DELETE triggers with recursive_triggers=OFF.
    # Guard its INSERT independently; existing marker identities are immutable.
    name = 'retained_origin_marker_insert_v1'
    result[name] = (f'CREATE TRIGGER {name} BEFORE INSERT ON {TABLE} WHEN '
        f'EXISTS(SELECT 1 FROM {TABLE} f WHERE f.session_id=NEW.session_id OR f.route=NEW.route) '
        "BEGIN SELECT RAISE(ABORT,'retained origin custody is immutable'); END")
    return result


def _schema(conn):
    # Do not create missing retained source tables/targets as a side effect.
    if any(not table_exists(conn, table) for table in ('state_meta', 'binding_targets', 'gateway_routing')):
        refuse()
    conn.execute('CREATE TABLE IF NOT EXISTS coordination (namespace TEXT,key TEXT,value TEXT NOT NULL,PRIMARY KEY(namespace,key))')
    conn.execute(f'CREATE TABLE IF NOT EXISTS {TABLE} (session_id TEXT PRIMARY KEY,install_id TEXT NOT NULL,'
        'profile_home TEXT NOT NULL,epoch INTEGER NOT NULL,route TEXT NOT NULL UNIQUE,keys_json TEXT NOT NULL,payload TEXT NOT NULL)')
    for name, sql in _triggers().items():
        old = conn.execute('SELECT sql FROM sqlite_master WHERE type=\'trigger\' AND name=?', (name,)).fetchone()
        if old is None:
            conn.execute(sql)
        elif old[0] != sql:
            refuse()


def _capture(conn, sid):
    from gateway.session_policy import restore_policy
    raw = conn.execute('SELECT value FROM state_meta WHERE key=?', (POLICY_PREFIX + sid,)).fetchone()
    if raw is None or type(raw[0]) is not str:
        refuse()
    try:
        receipt = json.loads(raw[0])
        binding = binding_record(receipt)
        if (binding.session_id != sid or binding.lineage != (sid,)
                or binding.entry['session_id'] != sid or binding.entry['session_key'] != binding.route
                or not binding.route or type(binding.route) is not str
                or (sid != local_session_id(binding.profile_id, binding.principal_id, binding.request_id)
                    and binding.legacy_session_id != sid)):
            refuse()
        restore_policy(binding.policy)
        binding_identity(binding)
        if binding.legacy_session_id is not None:
            from .._coordination_payloads import _legacy_record_matches
            legacy = conn.execute('SELECT value FROM state_meta WHERE key=?', (LEGACY_PREFIX + sid,)).fetchone()
            if legacy is None or not _legacy_record_matches(legacy[0], session_id=sid,
                    profile_id=binding.profile_id, principal_id=binding.principal_id, legacy_session_id=sid):
                refuse()
        keys = marker_keys(sid, binding.route)
        targets = [dict(row) for row in conn.execute('SELECT * FROM binding_targets '
            'WHERE session_id=? OR owner_id=? OR parent_session_id=? ORDER BY session_id', (sid, sid, sid))]
        if (len(targets) != 1 or targets[0]['session_id'] != sid or targets[0]['owner_id'] != sid
                or targets[0]['parent_session_id'] is not None or targets[0]['route'] != binding.route):
            refuse()
        # Preserve raw marker values AND their absence. Coordination shadows are
        # a different local representation; refuse instead of silently dropping.
        marks = ','.join('?' for _ in keys)
        if conn.execute(f"SELECT 1 FROM coordination WHERE namespace='state_meta' AND key IN ({marks})", keys).fetchone():
            refuse()
        receipts = [dict(row) for row in conn.execute(f'SELECT key,value FROM state_meta WHERE key IN ({marks}) ORDER BY key', keys)]
        if any(type(row['value']) is not str for row in receipts):
            refuse()
        routes = select_routes(conn.execute('SELECT * FROM gateway_routing ORDER BY scope,session_key'), sid, binding.route)
        routes = _canonical_routes(routes)
        return dict(keys=keys, receipts=receipts, targets=targets, routing=routes)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        raise AuthorityRefusal('storage_unavailable', field='retained_origin_custody') from exc


def _read(conn, owner, sid, epoch):
    row = conn.execute(f'SELECT * FROM {TABLE} WHERE session_id=?', (sid,)).fetchone()
    if row is None:
        refuse()
    if (row['install_id'], row['profile_home'], row['epoch']) != (owner.install_id, owner.profile_home, epoch):
        refuse()
    for name, sql in _triggers().items():
        actual = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
        if actual is None or actual[0] != sql:
            refuse()
    captured = _capture(conn, sid)
    if (_encode(captured) != row['payload'] or _encode(captured['keys']) != row['keys_json']
            or captured['targets'][0]['route'] != row['route']):
        refuse()
    return FrozenClosure(owner, sid, epoch, row['payload'])


def _encode(value):
    try:
        result = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)
        if len(result.encode()) > 2 * 1024 * 1024:
            refuse()
        return result
    except (ValueError, TypeError, RecursionError) as exc:
        raise AuthorityRefusal('storage_unavailable', field='retained_origin_custody') from exc


def _source_epoch(conn, epoch):
    if not table_exists(conn, 'runtime_epoch'):
        refuse()
    row = conn.execute('SELECT epoch FROM runtime_epoch WHERE singleton=1').fetchone()
    if row is None or row[0] != epoch:
        refuse()


def _canonical_routes(routes):
    # The legacy unscoped index and the SessionStore-scoped index can both
    # retain the same route. Keep the scoped row, without deleting either
    # source row. Never choose between two independently scoped owners.
    if len(routes) == 1:
        return routes
    scoped = [row for row in routes if row['scope']]
    if len(routes) != 2 or len(scoped) != 1:
        refuse()
    from .origin_baseline import validate_routes
    canonical = scoped[0]
    legacy = next(row for row in routes if not row['scope'])
    # Display counters may differ; immutable identity/security fields may not.
    validate_routes([dict(legacy, scope=canonical['scope'])], [canonical])
    return [canonical]


def _derive_target(conn, sid):
    # Explicit repair of an auxiliary index, using exactly the same fields as
    # AuroraBindings.reserve. This is not a source-original session record.
    if conn.execute('SELECT 1 FROM binding_targets WHERE session_id=? OR owner_id=? OR parent_session_id=?',
            (sid, sid, sid)).fetchone():
        return
    row = conn.execute('SELECT value FROM state_meta WHERE key=?', (POLICY_PREFIX + sid,)).fetchone()
    try:
        binding = binding_record(json.loads(row[0]))
        started = datetime.fromisoformat(binding.entry['created_at'])
        if started.tzinfo is None or not math.isfinite(started.timestamp()):
            refuse()
        conn.execute('INSERT INTO binding_targets(session_id,owner_id,source,route,started_at) VALUES(?,?,?,?,?)',
            (sid, sid, binding.policy['source'], binding.route, started.timestamp()))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise AuthorityRefusal('storage_unavailable', field='retained_origin_target') from exc
    # The complete capture below validates singleton lineage, canonical ID,
    # policy, origin, aliases and markers before this transaction can commit.


def freeze(local, owner: Owner, session_id: str, epoch: int, *, derive_target: bool = False) -> FrozenClosure:
    if owner.profile_home != str(local.home) or type(epoch) is not int or not 0 < epoch < 2**63:
        refuse()
    def write(conn):
        _schema(conn)
        # Idempotent observation of a sealed cut does not allocate or advance
        # clocks. A later unrelated source epoch cannot change its frozen bytes.
        if conn.execute(f'SELECT 1 FROM {TABLE} WHERE session_id=?', (session_id,)).fetchone():
            return _read(conn, owner, session_id, epoch)
        _source_epoch(conn, epoch)
        if derive_target:
            _derive_target(conn, session_id)
        rows = _capture(conn, session_id)
        conn.execute(f'INSERT INTO {TABLE} VALUES(?,?,?,?,?,?,?)', (session_id, owner.install_id,
            owner.profile_home, epoch, rows['targets'][0]['route'], _encode(rows['keys']), _encode(rows)))
        return _read(conn, owner, session_id, epoch)
    return local.write(write)


def read(local, owner: Owner, session_id: str, epoch: int) -> FrozenClosure:
    if owner.profile_home != str(local.home) or type(epoch) is not int or not 0 < epoch < 2**63:
        refuse()
    def query(conn):
        if not table_exists(conn, TABLE):
            refuse()
        return _read(conn, owner, session_id, epoch)
    result = local.read(query, default=None, missing_table_default=False)
    if result is None:
        refuse()
    return result
