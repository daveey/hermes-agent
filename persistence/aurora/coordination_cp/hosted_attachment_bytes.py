"""Typed attachment-byte publication on the ORIGINAL hosted clock.

Requires the hosted-attachments CP extension. No endpoint probing, fallback,
local files, SQL callback or independent byte clock. New immutable bytes and
row publication are one replace; uncertain HTTP results are never replayed.
"""
from __future__ import annotations

import base64
import binascii
import copy
import hashlib
from dataclasses import dataclass, field
from typing import Any

from hermes_cli.control_plane import ControlPlaneError
from persistence.core.errors import AuthorityRefusal, Conflict
from .._transport import _detail
from persistence.gateway.hosted_rooms import AttachmentIntegrityError
from session_rules.hosted_attachments import MAX_ATTACHMENT_BYTES

from .._worker_graph_rows import bad, revision
from . import hosted_schema
from .hosted_graph import HostedPlacementTransaction, PlacementSnapshot
from .transaction import detached, proven_conflict


@dataclass
class AttachmentSnapshot(PlacementSnapshot):
    new_blobs: list[dict[str, str]] = field(default_factory=list)


class HostedAttachmentTransaction(HostedPlacementTransaction):
    def run_prepared(self, prepare, *, write):
        with self._lock:
            self.ensure_open(write=write)
            for attempt in range(4):
                response = self.client.call('hosted/read', placement=self.placement)
                if response.keys() != {'revision', 'snapshot'}:
                    raise bad()
                clock = revision(response['revision'])
                hosted_schema.validate(response['snapshot'], bounded=False, placement=self.placement)
                if write and clock == 2**63-1:
                    raise bad()
                current = AttachmentSnapshot(copy.deepcopy(response['snapshot']))
                reducer = prepare(copy.deepcopy(current))
                self.ensure_open(write=write)
                result = reducer(current)
                detached(result)
                self.ensure_open(write=write)
                if not write:
                    return copy.deepcopy(result)
                hosted_schema.validate(current.hosted, bounded=True, placement=self.placement)
                try:
                    ack = self.client.call('hosted-attachments/replace', placement=self.placement,
                                           expected_revision=clock, snapshot=copy.deepcopy(current.hosted),
                                           new_blobs=copy.deepcopy(current.new_blobs))
                except AuthorityRefusal as exc:
                    if attempt == 3 or not proven_conflict(exc):
                        raise
                    continue
                except Conflict as exc:
                    cause = exc.__cause__
                    if isinstance(cause, ControlPlaneError) and cause.status == 409 and _detail(cause)[0] == 'attachment_integrity':
                        raise AttachmentIntegrityError('canonical attachment blob is unavailable') from exc
                    raise
                if ack.keys() != {'revision'} or revision(ack['revision']) != clock+1:
                    raise bad()
                return copy.deepcopy(result)
            raise AssertionError('unreachable bounded attachment transition')

    def blob(self, row: dict[str, Any], *, offset: int = 0, length: int | None = None) -> bytes:
        self.ensure_open()
        size, digest, blob_id = row['size'], row['sha256'], row['blob_id']
        try:
            response = self.client.transport.request('POST', '/v1/coordination/hosted-attachments/blob',
                body={**self.client.owner.wire(), 'placement': self.placement, 'blob_id': blob_id, 'offset': offset, 'length': length},
                missing=lambda: AttachmentIntegrityError('canonical attachment blob is unavailable'))
        except Conflict as exc:
            cause = exc.__cause__
            if isinstance(cause, ControlPlaneError) and cause.status == 409 and _detail(cause)[0] == 'attachment_integrity':
                raise AttachmentIntegrityError('canonical attachment blob is unavailable') from exc
            raise
        if (not isinstance(response, dict) or response.keys() != {'blob_id', 'size', 'sha256', 'data_base64'}
                or response['blob_id'] != blob_id or type(response['size']) is not int
                or response['size'] != size or response['sha256'] != digest
                or not isinstance(response['data_base64'], str)
                or len(response['data_base64']) > 4*((MAX_ATTACHMENT_BYTES+2)//3)):
            raise AttachmentIntegrityError('canonical attachment blob size changed')
        try:
            data = base64.b64decode(response['data_base64'], validate=True)
        except (ValueError, binascii.Error) as exc:
            raise AttachmentIntegrityError('canonical attachment blob failed SHA-256 validation') from exc
        expected = size if length is None else min(length, size-offset)
        if len(data) != expected:
            raise AttachmentIntegrityError('canonical attachment blob size changed')
        if length is None and hashlib.sha256(data).hexdigest() != digest:
            raise AttachmentIntegrityError('canonical attachment blob failed SHA-256 validation')
        self.ensure_open()
        return data
