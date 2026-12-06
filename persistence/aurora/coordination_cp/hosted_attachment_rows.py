"""Pure attachment row steps; verified bytes are explicit immutable inputs.

These steps neither fetch bytes nor publish a CP cut. The caller must verify the
selected blobs before publishing, and publish new bytes and their rows under the
SAME original hosted revision. A list of blob rows is not proof of byte custody.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from persistence.gateway.hosted_rooms import (
    AttachmentConflictError, AttachmentNotFoundError, AttachmentQuotaError,
)
from session_rules import hosted_attachments as limits

from .hosted_rows import find

ATTACHMENTS = 'hosted_room_attachments'
BLOBS = 'hosted_room_attachment_blobs'
MANIFEST_FIELDS = ('attachment_id', 'kind', 'name', 'size', 'mime')


def metadata(row: Mapping[str, Any], *, idempotent: bool = False) -> dict[str, Any]:
    result = {key: row[key] for key in ('attachment_id', 'kind', 'name', 'size', 'mime', 'sha256', 'state', 'created_at')}
    result.update(created_at=float(row['created_at']), idempotent=idempotent)
    if row['event_id'] is not None:
        result['event_id'] = str(row['event_id'])
    return result


def owner_event(rows, room_id, event_id):
    return find(rows['hosted_room_events'], room_id=room_id, event_id=event_id)


def named_by_owner(rows, row):
    owner = owner_event(rows, row['room_id'], row['event_id'] or '')
    if owner is None:
        return False
    try:
        payload = json.loads(owner['payload_json'])
        return str(row['attachment_id']) in {
            str(item.get('attachment_id') or '') for item in payload.get('attachments', []) if isinstance(item, Mapping)
        }
    except (ValueError, TypeError, AttributeError, RecursionError):
        return False


def reconcile(rows, now):
    changed = 0
    for row in rows[ATTACHMENTS]:
        if row['state'] == 'committed' and row['expires_at'] is not None and named_by_owner(rows, row):
            row.update(expires_at=None, updated_at=now)
            changed += 1
    return changed


def prune(rows, now):
    for row in rows[ATTACHMENTS]:
        room = find(rows['hosted_rooms'], room_id=row['room_id'])
        if row['state'] == 'committed' and room is not None and room['disbanded_at'] is not None:
            row.update(state='disbanded', expires_at=room['disbanded_at']+limits.DISBANDED_GRACE_SECONDS, updated_at=now)
    expired = [row for row in rows[ATTACHMENTS] if row['expires_at'] is not None and row['expires_at'] <= now]
    released = Counter(row['blob_id'] for row in expired)
    expired_ids = {row['attachment_id'] for row in expired}
    rows[ATTACHMENTS][:] = [row for row in rows[ATTACHMENTS] if row['attachment_id'] not in expired_ids]
    removed = []
    for blob_id, count in released.items():
        blob = find(rows[BLOBS], blob_id=blob_id)
        if blob is None:
            continue
        if blob['ref_count'] <= count:
            rows[BLOBS].remove(blob)
            removed.append(blob_id)
        else:
            blob['ref_count'] -= count
    return len(expired), tuple(removed)


def put_selection(rows, *, room_id, upload_id, kind, name, mime, size, digest):
    """Validate in original order; return (existing upload, content blob).

    Quotas precede existing-content verification but follow upload replay. The
    caller verifies the returned blob before invoking ``finish_put``.
    """
    existing = find(rows[ATTACHMENTS], room_id=room_id, upload_id=upload_id)
    if existing is not None:
        if any(existing[key] != value for key, value in
               dict(kind=kind, name=name, mime=mime, size=size, sha256=digest).items()):
            raise AttachmentConflictError('upload_id was already used for different attachment content')
        return existing, find(rows[BLOBS], blob_id=existing['blob_id'])
    active = [row for row in rows[ATTACHMENTS] if row['room_id'] == room_id and row['state'] != 'disbanded']
    uploaded = [row for row in rows[ATTACHMENTS] if row['room_id'] == room_id and row['state'] == 'uploaded']
    if sum(row['size'] for row in active)+size > limits.MAX_ROOM_ATTACHMENT_BYTES:
        raise AttachmentQuotaError('room attachment quota exceeded')
    if len(active) >= limits.MAX_ROOM_ATTACHMENT_COUNT:
        raise AttachmentQuotaError('room attachment count quota exceeded')
    if len(rows[ATTACHMENTS]) >= limits.MAX_GATEWAY_ATTACHMENT_COUNT:
        raise AttachmentQuotaError('gateway attachment count quota exceeded')
    if (sum(row['size'] for row in uploaded)+size > limits.MAX_ROOM_UNCOMMITTED_BYTES
            or len(uploaded)+1 > limits.MAX_ROOM_UNCOMMITTED_COUNT):
        raise AttachmentQuotaError('room uncommitted upload quota exceeded')
    blob = find(rows[BLOBS], sha256=digest)
    if blob is None and sum(row['size'] for row in rows[BLOBS])+size > limits.MAX_GATEWAY_BLOB_BYTES:
        raise AttachmentQuotaError('gateway attachment quota exceeded')
    return None, blob


def finish_put(rows, *, existing, blob, room_id, upload_id, kind, name, mime, size, digest, attachment_id, blob_id, now):
    """Apply ONLY after the selected blob is verified or new bytes are staged.

    Random identifiers are allocated outside this reducer and remain frozen
    within an attempt. The final publisher must atomically verify byte custody.
    """
    if existing is not None:
        return metadata(existing, idempotent=True)
    if blob is None:
        rows[BLOBS].append(dict(blob_id=blob_id, sha256=digest, size=size, ref_count=1, created_at=now))
    else:
        blob_id = blob['blob_id']
        blob['ref_count'] += 1
    row = dict(attachment_id=attachment_id, upload_id=upload_id, room_id=room_id, event_id=None,
               kind=kind, name=name, catalog_name=limits.fold_catalog_text(name), size=size, mime=mime,
               sha256=digest, blob_id=blob_id, recipient_member_ids_json='[]', viewer_access=0,
               state='uploaded', created_at=now, updated_at=now, expires_at=now+limits.UNCOMMITTED_TTL_SECONDS)
    rows[ATTACHMENTS].append(row)
    return metadata(row)


def commit_selection(rows, *, room_id, event_id, manifest, recipients_json, viewer_access, now):
    """Select and validate every entry before changing any commitment."""
    selected, transitioned = [], []
    for entry in manifest:
        row = find(rows[ATTACHMENTS], attachment_id=entry['attachment_id'])
        if row is None or row['room_id'] != room_id:
            raise AttachmentNotFoundError('attachment is not uploaded for this room')
        if {key: row[key] for key in MANIFEST_FIELDS} != entry:
            raise AttachmentConflictError('attachment manifest metadata does not match the uploaded bytes')
        if row['expires_at'] is not None and row['expires_at'] <= now:
            raise AttachmentNotFoundError('attachment has expired')
        if row['state'] == 'disbanded':
            raise AttachmentNotFoundError('attachment belongs to a disbanded room')
        if row['state'] == 'committed' and (
                (row['event_id'] or '') != event_id or row['recipient_member_ids_json'] != recipients_json
                or bool(row['viewer_access']) != bool(viewer_access)):
            raise AttachmentConflictError('attachment is already owned by a different room event')
        if row['state'] == 'uploaded':
            transitioned.append(entry['attachment_id'])
        selected.append(row)
    return selected, transitioned


def finish_commit(rows, *, event_id, manifest, transitioned, recipients_json, viewer_access, expires_at, now):
    # Keep duplicate manifest entries: SQLite's second fenced UPDATE refuses,
    # and the enclosing CP cut must roll back the first mutation too.
    for entry in manifest:
        if entry['attachment_id'] not in transitioned:
            continue
        row = find(rows[ATTACHMENTS], attachment_id=entry['attachment_id'])
        if row is None or row['state'] != 'uploaded':
            raise AttachmentConflictError('attachment changed during message commitment')
        row.update(event_id=event_id, recipient_member_ids_json=recipients_json, viewer_access=int(bool(viewer_access)),
                   state='committed', updated_at=now, expires_at=expires_at)
    return tuple(transitioned)


def abort(rows, *, room_id, event_id, attachment_ids: Sequence[str], now):
    ids = set(attachment_ids)
    owner = owner_event(rows, room_id, event_id)
    if owner is not None:
        published = {entry.get('attachment_id') for entry in json.loads(owner['payload_json']).get('attachments', [])
                     if isinstance(entry, Mapping)}
        ids -= published
    changed = 0
    for row in rows[ATTACHMENTS]:
        if row['room_id'] == room_id and row['event_id'] == event_id and row['state'] == 'committed' and row['attachment_id'] in ids:
            row.update(event_id=None, recipient_member_ids_json='[]', viewer_access=0, state='uploaded',
                       updated_at=now, expires_at=now+limits.UNCOMMITTED_TTL_SECONDS)
            changed += 1
    return changed


def viewer_room(rows, *, room_id, authority_gateway_id, authority_epoch):
    room = find(rows['hosted_rooms'], room_id=room_id)
    if (room is None or room['disbanded_at'] is not None or room['authority_gateway_id'] != authority_gateway_id
            or room['authority_epoch'] != authority_epoch):
        raise AttachmentNotFoundError('Group Chat viewer authority changed')
    # Neither optional table has a producer/schema in the primary source.
    # Absence matches the original table_exists check; unknown CP fields are
    # refused by strict snapshot decoding, never silently imported here.
    if any(find(rows.get(label, []), room_id=room_id) is not None for label in ('hosted_room_quarantine', 'hosted_room_disband_fences')):
        raise AttachmentNotFoundError('Group Chat is unavailable to viewers')


def read_selection(rows, *, room_id, attachment_id, recipient_member_id, normalized_event, viewer, now, reconciled=True):
    row = find(rows[ATTACHMENTS], attachment_id=attachment_id, room_id=room_id)
    if row is None or row['state'] != 'committed':
        raise AttachmentNotFoundError('attachment is not committed for this room')
    if row['expires_at'] is not None and row['expires_at'] <= now and (reconciled or not named_by_owner(rows, row)):
        raise AttachmentNotFoundError('attachment has expired')
    if normalized_event is not None and (row['event_id'] or '') != normalized_event:
        raise AttachmentNotFoundError('attachment is not owned by this room event')
    if row['viewer_access']:
        owner = owner_event(rows, room_id, row['event_id'] or '')
        payload = json.loads(owner['payload_json']) if owner is not None and owner['kind'] in ('message.user', 'message.member') else None
        published = payload.get('attachments') if isinstance(payload, Mapping) else None
        if not isinstance(published, list) or {key: row[key] for key in MANIFEST_FIELDS} not in published:
            raise AttachmentNotFoundError('attachment is not published in this room')
    recipients = json.loads(row['recipient_member_ids_json'])
    if viewer:
        if row['viewer_access'] != 1:
            raise AttachmentNotFoundError('attachment is unavailable to Group Chat viewers')
    elif recipient_member_id not in recipients:
        raise AttachmentNotFoundError('attachment is unavailable to this recipient')
    return row
