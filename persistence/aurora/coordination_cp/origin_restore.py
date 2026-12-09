"""Bounded retained-origin cold preparation, without constructor activation.

A fresh complete physical cut must match the exported raw closure digest. This
is not a lease, admission grant or exact-source hydration. Consumers must still
use the normal FIFO and claimed-note writer, never dispatch from this result.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from ...authority.bindings import SessionBinding, local_session_id
from ...conversation.sessions import BOUNDARY_END_REASONS
from ...core.errors import AuthorityRefusal
from persistence.authority.receipt_codec import binding_record
from . import origin_baseline, origin_observation, origin_reconciliation, origin_source
from .binding_rows import raw_get
from .origin_routing import select as select_routes


@dataclass(frozen=True)
class RetainedOrigin:
    binding: SessionBinding
    policy: object
    observation: origin_observation.OriginObservation


@dataclass(frozen=True)
class RetainedOriginView:
    """Read-only identity of an already mounted origin, deliberately without a claim guard."""
    binding: SessionBinding
    policy: object


def refuse(reason='storage_unavailable'):
    raise AuthorityRefusal(reason, field='retained_origin_restore')


def _marker(cut, owner, sid):
    marker = json.loads(raw_get(cut.graph, origin_reconciliation.PREFIX + sid))
    if (type(marker) is not dict or marker.keys() != {'version', 'representation', 'sha256',
            'source_epoch', 'install_id', 'profile_home'}
            or type(marker['version']) is not int or marker['version'] != 1
            or marker['representation'] != 'retained_auxiliary_closure_not_source_original'
            or marker['install_id'] != owner.install_id or marker['profile_home'] != owner.profile_home
            or type(marker['source_epoch']) is not int or not 0 < marker['source_epoch'] < 2**63):
        refuse()
    return marker


def _closure(cut, owner, sid, frozen=None):
    graph = cut.graph
    marker = _marker(cut, owner, sid)
    binding = binding_record(json.loads(raw_get(graph, origin_source.POLICY_PREFIX + sid)))
    if (binding.session_id != sid or binding.lineage != (sid,)
            or binding.entry.get('session_id') != sid or binding.entry.get('session_key') != binding.route
            or (sid != local_session_id(binding.profile_id, binding.principal_id, binding.request_id)
                and binding.legacy_session_id != sid)):
        refuse()
    targets = [row for row in graph.authority['targets'] if sid in
        (row['session_id'], row['owner_id'], row['parent_session_id'])]
    if (len(targets) != 1 or targets[0]['session_id'] != sid or targets[0]['owner_id'] != sid
            or targets[0]['parent_session_id'] is not None or targets[0]['route'] != binding.route):
        refuse()
    if targets[0]['end_reason'] == 'compression' or targets[0]['end_reason'] in BOUNDARY_END_REASONS:
        refuse()
    keys = origin_source.marker_keys(sid, binding.route)
    receipts = sorted([row for row in graph.authority['receipts'] if row['key'] in keys], key=lambda row: row['key'])
    if any(row['key'] in {*keys, origin_reconciliation.PREFIX + sid} for row in graph.metadata['entries']):
        refuse()
    routes = select_routes(graph.authority['routing'], sid, binding.route)
    if len(routes) != 1:
        refuse()
    if frozen is None:
        # Source-independent callers retain the original exact-closure contract.
        payload = origin_source._encode(dict(keys=keys, receipts=receipts, targets=targets, routing=routes))
        if hashlib.sha256(payload.encode()).hexdigest() != marker['sha256']:
            refuse()
        frozen = origin_source.FrozenClosure(owner, sid, marker['source_epoch'], payload)
    else:
        origin_baseline.authenticate(frozen, owner, sid, marker)
        original = frozen.rows()
        if origin_source._encode(dict(keys=keys, receipts=receipts, targets=targets)) != origin_source._encode(
                {key: original[key] for key in ('keys', 'receipts', 'targets')}):
            refuse()
        origin_baseline.validate_routes(original['routing'], routes)
    origin_reconciliation._identity(frozen, cut)
    # This first cold path cannot interpret retirement/close/history/fence
    # markers as permission. Legacy identity is the sole allowed extra marker.
    allowed = {origin_source.POLICY_PREFIX + sid}
    if binding.legacy_session_id is not None:
        from .._coordination_payloads import _legacy_record_matches
        legacy_key = origin_source.LEGACY_PREFIX + sid
        if not _legacy_record_matches(raw_get(graph, legacy_key), session_id=sid,
                profile_id=binding.profile_id, principal_id=binding.principal_id, legacy_session_id=sid):
            refuse()
        allowed.add(legacy_key)
    if any(row['key'] not in allowed for row in receipts):
        refuse()
    return binding


def validate_view(cut, owner, session_id, *, epoch, frozen=None):
    """Validate fresh provenance/topology for a warm read, never execution eligibility.

    A running or unknown admission does not hide its transcript from its existing
    viewers. Cold mounting and every new claim still require ``validate`` below.
    """
    try:
        if type(epoch) is not int or not 0 < epoch < 2**63:
            refuse('stale_epoch')
        epochs = cut.graph.authority['epochs']
        if len(epochs) != 1 or epochs[0]['epoch'] != epoch:
            refuse('stale_epoch')
        binding = _closure(cut, owner, session_id, frozen)
        if any(row['session_id'] == session_id for row in cut.graph.authority['peers']):
            refuse()
        for row in cut.graph.authority['receipts']:
            if not row['key'].startswith(origin_source.POLICY_PREFIX) or row['key'] == origin_source.POLICY_PREFIX + session_id:
                continue
            try:
                other = json.loads(row['value'])
            except (ValueError, TypeError, RecursionError):
                # An unparseable unrelated receipt supplies no continuation.
                continue
            if (type(other) is dict and (session_id in other.get('lineage', [])
                    or (type(other.get('entry')) is dict and other['entry'].get('session_id') == session_id))):
                refuse()
        record, facts = cut.runtime.record, cut.facts
        if (record.session_id != session_id or record.parent_session_id is not None or record.reset_from is not None
                or record.end_reason == 'compression' or record.end_reason in BOUNDARY_END_REASONS or facts['children']
                or facts['conversation_id'] != session_id):
            refuse()
        from gateway.session_policy import restore_policy
        return RetainedOriginView(binding, restore_policy(binding.policy))
    except AuthorityRefusal:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError) as exc:
        raise AuthorityRefusal('storage_unavailable', field='retained_origin_restore') from exc


def validate(cut, owner, session_id, *, epoch, frozen=None):
    """Pure cold/preclaim verdict; started/unknown work is never reconstructed.

    Expired leases are judged against the server's snapshot, not a worker clock.
    Every claim needs a fresh observation and the common CP transaction's fences.
    """
    view = validate_view(cut, owner, session_id, epoch=epoch, frozen=frozen)
    try:
        facts = cut.facts
        if any(row['status'] == 'unknown' for row in facts['admissions']):
            refuse('unknown_execution')
        if any(row['status'] != 'queued' for row in facts['admissions']):
            refuse('admission_conflict')
        at = datetime.fromisoformat(facts['observed_at'])
        if any(datetime.fromisoformat(row['expires_at']) > at for row in facts['native_turn_leases']):
            refuse('admission_conflict')
        if any(row['expires_at'] > at.timestamp() for row in facts['imported_turn_leases']):
            refuse('admission_conflict')
        workers = cut.graph.workers
        if any(row['session_id'] == session_id and row['status'] in ('registered', 'running', 'unknown')
                for row in workers['executions']):
            refuse('unknown_execution')
        if any(row['session_id'] == session_id and row['expires_at'] > at.timestamp()
                for row in workers['compression_locks']):
            refuse('admission_conflict')
        if any(row['session_id'] == session_id for row in workers['handoffs']):
            refuse()
        return RetainedOrigin(view.binding, view.policy, cut)
    except AuthorityRefusal:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError) as exc:
        raise AuthorityRefusal('storage_unavailable', field='retained_origin_restore') from exc


def _read_baseline(ctx, cut, sid, source):
    if source is None:
        return None  # original source-independent exact-digest contract
    try:
        marker = _marker(cut, ctx.coordination_owner, sid)
        return origin_baseline.read(source, ctx.coordination_owner, sid, marker)
    except AuthorityRefusal:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError) as exc:
        raise AuthorityRefusal('storage_unavailable', field='retained_origin_restore') from exc


def read(ctx, session_id, *, epoch, source=None):
    """Explicit fresh cold preparation; never selected as an exception fallback."""
    cut = origin_observation.read(ctx, session_id)
    frozen = _read_baseline(ctx, cut, session_id, source)
    return validate(cut, ctx.coordination_owner, session_id, epoch=epoch, frozen=frozen)


def read_view(ctx, session_id, *, epoch, source=None):
    """One fresh, read-only cut; no retry, cached fallback, publication or guard."""
    cut = origin_observation.read(ctx, session_id)
    frozen = _read_baseline(ctx, cut, session_id, source)
    return validate_view(cut, ctx.coordination_owner, session_id, epoch=epoch, frozen=frozen)
