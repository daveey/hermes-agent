"""Explicit, non-replayed retained closure publication into its physical owner.

Only source-fenced bytes move. This is not cold restore, lineage adoption, a
session constructor or delivery authorization. No installed caller selects it.
After an uncertain attempt use inspect(), never retry publication automatically.
"""
from __future__ import annotations

import copy
import hashlib
import json

from ...core.errors import AuthorityRefusal
from persistence.authority.receipt_codec import binding_record
from ...migrations.retained_coordination import table_exists
from . import origin_observation, origin_source
from .origin_routing import select as select_routes
from .binding_rows import raw_get, raw_has, raw_put
from .transaction import CoordinationClient, GraphTransaction

PREFIX = 'aurora.retained_origin_closure.v1.'
ATTEMPTS = 'retained_origin_publication_v1'


def _marker(frozen):
    return json.dumps(dict(version=1, representation='retained_auxiliary_closure_not_source_original',
        sha256=hashlib.sha256(frozen.payload.encode()).hexdigest(), source_epoch=frozen.epoch,
        **frozen.owner.wire()), sort_keys=True, separators=(',', ':'))


def _attempted(conn, sid):
    return table_exists(conn, ATTEMPTS) and conn.execute(
        f'SELECT 1 FROM {ATTEMPTS} WHERE session_id=?', (sid,)).fetchone() is not None


def _check_unattempted(local, sid):
    if local.read(lambda conn: _attempted(conn, sid), default=False):
        raise AuthorityRefusal('unknown_execution', field='retained_origin_publication',
            detail='Publication already attempted; inspect destination without replay')


def _begin(local, frozen, epoch, guard):
    def write(conn):
        # Durable source read and attempt publication share BEGIN IMMEDIATE.
        if origin_source._read(conn, frozen.owner, frozen.session_id, frozen.epoch) != frozen:
            origin_source.refuse()
        if _attempted(conn, frozen.session_id):
            raise AuthorityRefusal('unknown_execution')
        conn.execute(f'CREATE TABLE IF NOT EXISTS {ATTEMPTS} ('
            'session_id TEXT PRIMARY KEY,payload_digest TEXT NOT NULL,physical_epoch INTEGER NOT NULL,guard TEXT NOT NULL)')
        for op in ('UPDATE', 'DELETE'):
            conn.execute(f'CREATE TRIGGER IF NOT EXISTS retained_origin_publication_{op.lower()}_v1 '
                f'BEFORE {op} ON {ATTEMPTS} BEGIN SELECT RAISE(ABORT,\'origin publication attempt is immutable\'); END')
        conn.execute(f'CREATE TRIGGER IF NOT EXISTS retained_origin_publication_insert_v1 BEFORE INSERT ON {ATTEMPTS} '
            f'WHEN EXISTS(SELECT 1 FROM {ATTEMPTS} WHERE session_id=NEW.session_id) '
            "BEGIN SELECT RAISE(ABORT,'origin publication attempt is immutable'); END")
        conn.execute(f'INSERT INTO {ATTEMPTS} VALUES(?,?,?,?)', (frozen.session_id,
            hashlib.sha256(frozen.payload.encode()).hexdigest(), epoch, json.dumps(guard, sort_keys=True)))
    local.write(write)


def _merge(state, frozen, epoch):
    epochs = state.authority['epochs']
    if type(epoch) is not int or not 0 < epoch < 2**63 or len(epochs) != 1 or epochs[0]['epoch'] != epoch:
        raise AuthorityRefusal('stale_epoch')
    rows = frozen.rows()
    # A source absence must not erase or bless a conflicting destination marker.
    source = {row['key']: row['value'] for row in rows['receipts']}
    for key in rows['keys']:
        if raw_has(state, key) and (key not in source or raw_get(state, key) != source[key]):
            raise AuthorityRefusal('admission_conflict')
        if any(row['key'] == key for row in state.metadata['entries']):
            raise AuthorityRefusal('admission_conflict')
    sid = frozen.session_id
    existing = [row for row in state.authority['targets'] if sid in
        (row['session_id'], row['owner_id'], row['parent_session_id'])]
    if existing and existing != rows['targets']:
        raise AuthorityRefusal('admission_conflict')
    route = rows['targets'][0]['route']
    current = select_routes(state.authority['routing'], sid, route)
    if current and current != rows['routing']:
        raise AuthorityRefusal('admission_conflict')
    key, marker = PREFIX + sid, _marker(frozen)
    if raw_has(state, key) and raw_get(state, key) != marker:
        raise AuthorityRefusal('admission_conflict')
    for row in rows['receipts']:
        raw_put(state, row['key'], row['value'])
    if not existing:
        state.authority['targets'].extend(copy.deepcopy(rows['targets']))
    if not current:
        state.authority['routing'].extend(copy.deepcopy(rows['routing']))
    raw_put(state, key, marker)


def _identity(frozen, cut):
    raw = next(row['value'] for row in frozen.rows()['receipts']
        if row['key'] == origin_source.POLICY_PREFIX + frozen.session_id)
    binding = binding_record(json.loads(raw))
    expected = origin_source.binding_identity(binding)
    record = cut.runtime.record
    if any(getattr(record, key) != value for key, value in expected.items()):
        raise AuthorityRefusal('admission_conflict', field='retained_origin_identity')
    return expected


class _GuardedClient(CoordinationClient):
    def __init__(self, ctx, sid, epoch, guard, identity):
        super().__init__(ctx.transport, ctx.coordination_owner)
        self.sid, self.epoch, self.guard, self.identity = sid, epoch, guard, identity

    def call(self, path, **body):
        if path == 'worker-graph/replace':
            return super().call('runtime/bindings/typed-legacy-origin/reconcile', **body,
                session_id=self.sid, expected_epoch=self.epoch,
                expected_identity=self.identity,
                **{'expected_' + key: value for key, value in self.guard.items()})
        return super().call(path, **body)


def publish(local, ctx, session_id, *, source_epoch, physical_epoch):
    """One explicit attempt; definitive CAS conflicts alone can recompute reducer.

    Even a crash before dispatch leaves an immutable attempted marker. This is a
    safe false hold, not permission to repeat a possibly committed publication.
    """
    ctx.require_writable()
    if ctx.coordination_owner is None:
        raise AuthorityRefusal('storage_unavailable')
    _check_unattempted(local, session_id)  # before even a remote observation
    frozen = origin_source.read(local, ctx.coordination_owner, session_id, source_epoch)
    cut = origin_observation.read(ctx, session_id)
    identity = _identity(frozen, cut)
    # Preflight conflict validation is side-effect-free. The guarded server
    # independently rechecks owner, typed provenance, generation and epoch.
    _merge(copy.deepcopy(cut.graph), frozen, physical_epoch)
    _begin(local, frozen, physical_epoch, cut.runtime_revisions)
    transaction = GraphTransaction(_GuardedClient(ctx, session_id, physical_epoch, cut.runtime_revisions, identity),
        read_only=False, preserve_epoch=True)
    transaction.run(lambda state: _merge(state, frozen, physical_epoch), write=True)
    return inspect(local, ctx, session_id, source_epoch=source_epoch)


def inspect(local, ctx, session_id, *, source_epoch):
    """Explicit readback after an ACK or unknown attempt; never a recovery write."""
    if ctx.coordination_owner is None:
        raise AuthorityRefusal('storage_unavailable')
    frozen = origin_source.read(local, ctx.coordination_owner, session_id, source_epoch)
    cut = origin_observation.read(ctx, session_id)
    _identity(frozen, cut)
    if raw_get(cut.graph, PREFIX + session_id) != _marker(frozen):
        raise AuthorityRefusal('storage_unavailable', field='retained_origin_publication')
    before = cut.graph.wire()
    epochs = cut.graph.authority['epochs']
    if len(epochs) != 1:
        raise AuthorityRefusal('stale_epoch')
    _merge(cut.graph, frozen, epochs[0]['epoch'])
    if cut.graph.wire() != before:
        raise AuthorityRefusal('storage_unavailable', field='retained_origin_publication')
    return cut
