"""Explicit non-original runtime observations and claimed completion notes.

Never feed these projections into exact readers, policy recovery or compression
selection. The server independently rechecks ownership and the claimed lease on
write; an observation is not a write grant. Unknown outcomes are never retried.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ...conversation.sessions import SessionRecord
from ...core.errors import AuthorityRefusal
from .._codec import session_record
from .._worker_graph_rows import bad
from .session_records import _rows
from .transaction import CoordinationClient

PROVENANCE = 'aurora_projection_not_source_original'
ENDPOINT = '/v1/coordination/runtime/sessions/original-cells/messages/read'


@dataclass(frozen=True)
class TypedLegacySession:
    """A labelled projection, deliberately not an exact SessionRecord cut."""
    record: SessionRecord
    representation: str = 'typed_legacy'
    exact_originals_available: bool = False
    provenance: str = PROVENANCE


def observe(ctx, session_id):
    """Typed observation, or None for a validated exact-cut envelope.

    None selects the caller's unchanged exact reader, never a projection fallback
    after a refused read. Missing sessions are represented by that exact reader.
    """
    value = CoordinationClient(ctx.transport, ctx.coordination_owner).call(
        'runtime/sessions/original-cells/records/read', session_id=session_id, allow_typed_legacy=True)
    return decode(value, ctx.coordination_owner, session_id)


def decode(value, owner, session_id):
    """Decode the disjoint envelope, also inside a composed observation cut."""
    if 'representation' not in value:
        _rows(value)
        return None
    if (value.keys() != {'representation', 'provenance', 'exact_originals_available', 'session', 'messages_endpoint'}
            or value['representation'] != 'typed_legacy' or value['provenance'] != PROVENANCE
            or value['exact_originals_available'] is not False or value['messages_endpoint'] != ENDPOINT):
        raise bad()
    row = value['session']
    if (type(row) is not dict or row.get('id') != session_id
            or row.get('coordination_install_id') != owner.install_id
            or row.get('coordination_profile_home') != owner.profile_home
            or 'source_row_order' in row or 'original_compression_cells' in row
            or type(row.get('metadata')) is not dict or type(row.get('source')) is not str):
        raise bad()
    marker = dict(version=1, install_id=owner.install_id, provenance=PROVENANCE, representation='typed_legacy')
    if row['metadata'].get('_cp_legacy_projection') != marker:
        raise bad()
    # No permissive lifecycle defaults may turn malformed/absent close data into
    # an unattended wake. CP stores these instants as ISO timestamptz strings.
    for key in ('started_at', 'ended_at'):
        if key not in row or (key == 'started_at' and row[key] is None):
            raise bad()
        if row[key] is not None:
            try:
                if type(row[key]) is not str or datetime.fromisoformat(row[key]).tzinfo is None:
                    raise bad()
            except ValueError as exc:
                raise bad() from exc
    meta = row['metadata']
    for key in ('session_key', 'chat_id', 'user_id', 'end_reason'):
        if meta.get(key) is not None and type(meta[key]) is not str:
            raise bad()
    return TypedLegacySession(session_record(row))


def append(ctx, session_id, admission_id, content, display_kind, metadata, *, epoch, generation, claimed_session_id):
    ctx.require_writable()
    if claimed_session_id != session_id:
        raise AuthorityRefusal('storage_unavailable')
    if any(type(number) is not int or not 0 < number < 2**63 for number in (epoch, generation)):
        raise AuthorityRefusal('invalid_params')
    result = CoordinationClient(ctx.transport, ctx.coordination_owner).call(
        'runtime/sessions/typed-legacy/completion-note/append', session_id=session_id,
        admission_id=admission_id, content=content, display_kind=display_kind,
        display_metadata=dict(metadata), epoch=epoch, generation=generation)
    if (result.keys() != {'representation', 'exact_originals_available', 'message_id_namespace', 'message_id', 'deduplicated'}
            or result['representation'] != 'typed_legacy' or result['exact_originals_available'] is not False
            or result['message_id_namespace'] != 'cp' or type(result['message_id']) is not int
            or result['message_id'] <= 0 or type(result['deduplicated']) is not bool):
        raise bad()
    # Keep CP IDs in the labelled acknowledgement, not a source MessageId.
    return result
