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
from .._transport import quote
from .transaction import CoordinationClient

PROVENANCE = 'aurora_projection_not_source_original'


@dataclass(frozen=True)
class TypedLegacySession:
    """A labelled projection, deliberately not an exact SessionRecord cut."""
    record: SessionRecord
    representation: str = 'typed_legacy'
    exact_originals_available: bool = False
    provenance: str = PROVENANCE


def observe(ctx, session_id):
    """Read a profile-scoped relational row, never an original-cell cut or fallback.

    The GET may resolve prefixes; decode requires the exact requested identity.
    Missing or refused observations cannot select a retired original reader.
    """
    value = ctx.transport.request(
        'GET', f'/v1/sessions/{quote(session_id)}',
        query={'profile_name': ctx.profile}, entity_id=session_id)
    return decode(value, ctx.profile, session_id)


def decode(value, profile, session_id):
    """Label a plain relational row without claiming original-cell provenance."""
    if type(value) is not dict or type(value.get('session')) is not dict:
        raise bad()
    row = value['session']
    if (type(row) is not dict or row.get('id') != session_id
            or row.get('profile_name') != profile
            or 'source_row_order' in row or 'original_compression_cells' in row
            or type(row.get('metadata')) is not dict or type(row.get('source')) is not str):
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
