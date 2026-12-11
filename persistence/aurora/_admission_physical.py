"""Typed atomic admission extras on the physical CP authority path.

Hosted authorization is a pure reducer over the original eight-clock cut. The
admission command holds/compares those same clocks through insertion, so a
revocation after observation is a proven no-write conflict, never a split check.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from ..core.errors import AuthorityRefusal
from ._transport import quote
from .coordination_cp.hosted_authority import member_authorized
from .coordination_cp.hosted_graph import HOSTED_DOMAINS, HostedGraphTransaction, HostedSnapshot
from .coordination_cp.transaction import CoordinationClient, proven_conflict
from .coordination_cp.relational_receipts import RelationalReceipts
from ..authority.receipt_codec import binding_record
import json


def receipt_target(ctx, session_id, raw=None):
    """Resolve configuration, not authority: CP rechecks the bytes at enqueue/claim.

    Durable admissions retain the physical identity. Never rewrite returned rows
    into a logical alias FIFO or send old-root claims after adoption.
    """
    if not ctx.relational_receipts:
        return session_id, raw
    owner = ctx.coordination_owner or ctx.runtime_scope
    if owner is None:
        return session_id, raw
    receipts = RelationalReceipts(ctx.transport, owner)
    if raw is None:
        stored = receipts.read_raw(session_id)
        if stored is None:
            return session_id, None
        saved = binding_record(json.loads(stored))
        if saved.profile_id != owner.profile_home or session_id not in (saved.session_id, saved.current_target):
            raise AuthorityRefusal('owner_mismatch')
        return saved.current_target, stored
    saved = binding_record(json.loads(raw))
    if saved.profile_id != owner.profile_home or session_id not in (saved.session_id, saved.current_target):
        raise AuthorityRefusal('owner_mismatch')
    return saved.current_target, receipts._expected(saved.session_id, raw)


def prior_admission(ctx, raw, *, principal_id, request_id):
    """Find an immutable request identity on older FIFOs, never replay it anew."""
    if raw is None:
        return None
    from ._runtime_physical import admissions
    saved = binding_record(json.loads(raw))
    if len(saved.lineage) == 1:
        return None
    rows = admissions(ctx, request_id=request_id, principal_id=principal_id)
    found = [row for row in rows if (row.get('target_session_id') or row.get('session_id')) in saved.lineage[:-1]]
    if len(found) > 1:
        raise AuthorityRefusal('admission_conflict')
    return found[0] if found else None


def admit(ctx, *, epoch, principal_id, session_id, request_id, payload, intent,
          gate, replaces, supersedes, hosted, fold, api_target) -> dict[str, Any]:
    client = CoordinationClient(ctx.transport, ctx.coordination_owner)
    transaction = HostedGraphTransaction(client, read_only=ctx.read_only)
    for attempt in range(4):
        ctx.require_writable()
        fields: dict[str, Any] = {}
        target, raw = receipt_target(ctx, session_id)
        prior = prior_admission(ctx, raw, principal_id=principal_id, request_id=request_id)
        if prior is not None:
            from ._runtime_physical import observation
            from ._codec import admission_record
            from ..authority.vocabulary import ADMITTED_REQUEST_CONFLICT, admission_fingerprint, retry_input
            if observation(ctx)['epoch'] != epoch:
                raise AuthorityRefusal('stale_epoch')
            record = admission_record(prior)
            original = admission_fingerprint(canonical_target=record.target_session_id, payload=retry_input(record.payload))
            retried = admission_fingerprint(canonical_target=record.target_session_id, payload=retry_input(payload))
            if original != retried or record.intent != intent:
                raise AuthorityRefusal('admission_conflict', **ADMITTED_REQUEST_CONFLICT)
            if record.status != 'terminal':
                raise AuthorityRefusal('storage_unavailable')
            return {'admission': prior, 'replayed': True}
        if raw is not None:
            fields['relational_receipt'] = raw
        if hosted is not None:
            response = client.call('hosted-graph/read')
            if response.keys() != {'revisions', *HOSTED_DOMAINS}:
                from ._worker_graph_rows import bad
                raise bad()
            clocks = transaction._clocks(response['revisions'])
            snapshot = HostedSnapshot.decode({domain: response[domain] for domain in HOSTED_DOMAINS})
            allowed = member_authorized(snapshot, hosted, operation='submit')
            fields['hosted_authorization'] = {
                'expected_revisions': clocks,
                'refusal': None if allowed else {'reason': 'permission_denied'},
            }
        decided = gate() if callable(gate) else gate
        fields['gate'] = asdict(decided) if decided is not None else None
        fields['replaces'] = asdict(replaces) if replaces is not None else None
        fields['supersedes'] = supersedes
        fields['api_target'] = ({'settings': dict(api_target.settings), 'client_key': api_target.client_key}
                                if api_target is not None else None)
        fields['fold'] = ({'admission_id': fold.admission_id, 'skip_ids': sorted(fold.skip_ids)}
                          if fold is not None else None)
        ctx.require_writable()
        try:
            return ctx.transport.request('POST', f'/v1/sessions/{quote(target)}/admissions', body={
                'epoch': epoch, 'profile_name': ctx.profile, **ctx.runtime_fields(),
                'principal_id': principal_id, 'request_id': request_id, 'intent': intent,
                'payload': payload, **fields,
            })
        except AuthorityRefusal as exc:
            if hosted is None or attempt == 3 or not proven_conflict(exc):
                raise
    raise AssertionError('unreachable bounded hosted admission transition')
