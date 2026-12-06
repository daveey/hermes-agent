"""Attachment public verbs over pure rows and an atomic CP byte boundary.

Explicit injection until the matching CP byte extension is reviewed and merged.
No local byte or SQLite fallback. The original hosted clock covers both byte
references and metadata; viewer reads recheck authorization after byte I/O.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import secrets
import threading
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath

from persistence.core.identity import JsonValue
from persistence.gateway.hosted_rooms import AttachmentData, AttachmentError, AttachmentNotFoundError, HostedPlacement
from session_rules.hosted_rooms import clock

from . import hosted_attachment_rows as rows
from .hosted_attachment_bytes import HostedAttachmentTransaction

_STARTED: set[tuple[str, str, str]] = set()
_STARTED_LOCK = threading.RLock()


class CPHostedRoomAttachments:
    def __init__(self, profile: HostedAttachmentTransaction, shared: HostedAttachmentTransaction) -> None:
        self._profile, self._shared = profile, shared

    def _tx(self, placement):
        if placement == 'profile':
            return self._profile
        if placement == 'shared':
            return self._shared
        raise ValueError('unknown hosted placement')

    def _open(self, placement, now):
        tx = self._tx(placement)
        tx.ensure_open(write=True)
        owner = tx.client.owner
        home = PurePosixPath(owner.profile_home)
        if placement == 'shared' and home.parent.name == 'profiles':
            home = home.parent.parent
        key = owner.install_id, str(home), placement
        with _STARTED_LOCK:
            if key not in _STARTED:
                tx.run(lambda state: rows.reconcile(state.hosted, now), write=True)
                tx.run(lambda state: rows.prune(state.hosted, now)[0], write=True)
                _STARTED.add(key)
        return tx

    def _read_tx(self, placement, now):
        tx = self._tx(placement)
        tx.ensure_open()
        return tx if tx.read_only else self._open(placement, now)

    def prepare(self, *, placement: HostedPlacement, now: float | None = None) -> None:
        self._open(placement, clock(now))

    def put(self, *, placement: HostedPlacement, room_id: str, upload_id: str, kind: str, name: str, mime: str,
            data: bytes, now: float | None = None) -> Mapping[str, JsonValue]:
        digest, timestamp = hashlib.sha256(data).hexdigest(), clock(now)
        tx = self._open(placement, timestamp)
        tx.run(lambda state: rows.prune(state.hosted, timestamp)[0], write=True)
        selection = dict(room_id=room_id, upload_id=upload_id, kind=kind, name=name, mime=mime, size=len(data), digest=digest)
        attachment_id, blob_id = 'att_'+secrets.token_hex(16), 'blob_'+secrets.token_hex(16)
        def prepare(snapshot):
            existing, blob = rows.put_selection(snapshot.hosted, **selection)
            if blob is not None:
                tx.blob(existing if existing is not None else blob)
            def reduce(state):
                existing, blob = rows.put_selection(state.hosted, **selection)
                if existing is None and blob is None:
                    state.new_blobs.append(dict(blob_id=blob_id, data_base64=base64.b64encode(data).decode('ascii')))
                return rows.finish_put(state.hosted, **selection, existing=existing, blob=blob,
                                       attachment_id=attachment_id, blob_id=blob_id, now=timestamp)
            return reduce
        return tx.run_prepared(prepare, write=True)

    def commit_message_with_receipt(
        self, *, placement: HostedPlacement, room_id: str, event_id: str, manifest: Sequence[Mapping[str, JsonValue]],
        recipient_member_ids: Sequence[str], viewer_access: bool = False, retention_seconds: float | None = None,
        hold_until_event: bool = False, now: float | None = None,
    ) -> tuple[list[Mapping[str, JsonValue]], tuple[str, ...]]:
        normalized = [dict(entry) for entry in manifest]
        recipients_json, timestamp = json.dumps(sorted(recipient_member_ids), separators=(',', ':')), clock(now)
        expires_at = (timestamp+rows.limits.UNCOMMITTED_TTL_SECONDS if hold_until_event else
                      None if retention_seconds is None else timestamp+float(retention_seconds))
        tx = self._open(placement, timestamp)
        selection = dict(room_id=room_id, event_id=event_id, recipients_json=recipients_json,
                         viewer_access=viewer_access, now=timestamp)
        def prepare(snapshot):
            # Preserve per-entry validation THEN byte verification order.
            for entry in normalized:
                selected, _ = rows.commit_selection(snapshot.hosted, manifest=[entry], **selection)
                tx.blob(selected[0])
            def reduce(state):
                _, transitioned = rows.commit_selection(state.hosted, manifest=normalized, **selection)
                receipt = rows.finish_commit(state.hosted, event_id=event_id, manifest=normalized,
                    transitioned=transitioned, recipients_json=recipients_json, viewer_access=viewer_access,
                    expires_at=expires_at, now=timestamp)
                return normalized, receipt
            return reduce
        return tx.run_prepared(prepare, write=True)

    def abort_message_commit(self, *, placement: HostedPlacement, room_id: str, event_id: str,
                             attachment_ids: Sequence[str], now: float | None = None) -> int:
        ids = list(attachment_ids)
        if not ids:
            return 0
        timestamp = clock(now)
        return self._open(placement, timestamp).run(lambda state: rows.abort(state.hosted,
            room_id=room_id, event_id=event_id, attachment_ids=ids, now=timestamp), write=True)

    def _selection(self, tx, *, room_id, attachment_id, recipient_member_id, event_id, viewer, now):
        return tx.run(lambda state: copy.deepcopy(rows.read_selection(state.hosted,
            room_id=room_id, attachment_id=attachment_id, recipient_member_id=recipient_member_id or '',
            normalized_event=event_id, viewer=viewer, now=now, reconciled=not tx.read_only)), write=False)

    def read(self, *, placement: HostedPlacement, room_id: str, attachment_id: str, recipient_member_id: str | None,
             event_id: str | None = None, viewer: bool = False, now: float | None = None) -> AttachmentData:
        timestamp = clock(now)
        tx = self._read_tx(placement, timestamp)
        row = self._selection(tx, room_id=room_id, attachment_id=attachment_id, recipient_member_id=recipient_member_id,
                              event_id=event_id, viewer=viewer, now=timestamp)
        return AttachmentData(rows.metadata(row), tx.blob(row))

    def describe(self, *, placement: HostedPlacement, room_id: str, attachment_id: str, recipient_member_id: str,
                 event_id: str, now: float | None = None) -> Mapping[str, JsonValue]:
        timestamp = clock(now)
        tx = self._read_tx(placement, timestamp)
        return rows.metadata(self._selection(tx, room_id=room_id, attachment_id=attachment_id,
            recipient_member_id=recipient_member_id, event_id=event_id, viewer=False, now=timestamp))

    def read_range(self, *, placement: HostedPlacement, room_id: str, attachment_id: str, recipient_member_id: str,
                   event_id: str, offset: int, length: int, now: float | None = None) -> AttachmentData:
        timestamp = clock(now)
        tx = self._read_tx(placement, timestamp)
        row = self._selection(tx, room_id=room_id, attachment_id=attachment_id, recipient_member_id=recipient_member_id,
                              event_id=event_id, viewer=False, now=timestamp)
        if offset >= row['size']:
            raise AttachmentError('attachment range starts past the end')
        return AttachmentData(rows.metadata(row), tx.blob(row, offset=offset, length=length))

    def read_viewer(self, *, placement: HostedPlacement, room_id: str, attachment_id: str, event_id: str | None = None,
                    recipient_member_id: str | None = None, authority_gateway_id: str, authority_epoch: int,
                    now: float | None = None) -> AttachmentData:
        tx = self._read_tx(placement, clock(now))
        def select(state):
            rows.viewer_room(state.hosted, room_id=room_id, authority_gateway_id=authority_gateway_id, authority_epoch=authority_epoch)
            return copy.deepcopy(rows.read_selection(state.hosted, room_id=room_id, attachment_id=attachment_id,
                recipient_member_id=recipient_member_id or '', normalized_event=event_id, viewer=True,
                now=clock(now), reconciled=not tx.read_only))
        row = tx.run(select, write=False)
        data = tx.blob(row)
        current = tx.run(select, write=False)
        if current['blob_id'] != row['blob_id'] or rows.metadata(current) != rows.metadata(row):
            raise AttachmentNotFoundError('attachment changed during viewer read')
        return AttachmentData(rows.metadata(current), data)
