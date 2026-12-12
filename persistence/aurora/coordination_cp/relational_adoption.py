"""Typed compression cuts are CAS witnesses, never exact-original mutation input."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime

from ...authority.bindings import SessionBinding, local_session_id
from ...authority.receipt_codec import binding_record
from ...core.canonical import canonical_json
from ...core.errors import AuthorityRefusal, PermanentStoreError
from .._codec import session_record
from .transaction import proven_conflict


# Must equal the control plane's RECEIPT_MAX_BYTES (routes/relational_state.py); a smaller cap
# makes legitimate stored receipts unreadable (storage_unavailable at session restore).
MAX_RECEIPT_BYTES = 262144


def bad():
    return PermanentStoreError('Invalid typed adoption observation')


def _legacy_identity(meta, binding, session_id):
    """A self-adopted legacy row predates route stamping: absent identity fields are not a mismatch."""
    return (meta.get('chat_id') in (None, session_id)
            and meta.get('session_key') in (None, binding.route)
            and meta.get('user_id') in (None, binding.principal_id))


def _owned_row(row, owner, *, adopted_legacy):
    """The row carries this owner's coordination stamps; a self-adopted legacy root row that predates
    them (both absent) is owned by adoption itself. A foreign or half-present stamp still refuses."""
    stamps = (row['coordination_install_id'], row['coordination_profile_home'])
    return stamps == (owner.install_id, owner.profile_home) or adopted_legacy and stamps == (None, None)


@dataclass(frozen=True)
class AdoptionCut:
    raw: str
    cut: str
    binding: SessionBinding
    proposed: str
    sessions: tuple
    qualified: bool

    @classmethod
    def decode(cls, value, owner, session_id):
        try:
            if (type(value) is not dict or value.keys() != {'source', 'cut'}
                    or type(value['cut']) is not str or re.fullmatch('[0-9a-f]{64}', value['cut']) is None):
                raise bad()
            source = value['source']
            if type(source) is not dict or source.keys() != {'receipt', 'adopted_lineage', 'sessions'}:
                raise bad()
            raw, rows = source['receipt'], source['sessions']
            if type(raw) is not str or not 0 < len(raw.encode()) <= MAX_RECEIPT_BYTES or type(rows) is not list or not 1 <= len(rows) <= 100:
                raise bad()
            saved = json.loads(raw)
            binding = binding_record(saved)
            ids = [r['id'] for r in rows]
            if (binding.session_id != session_id or binding.profile_id != owner.profile_home
                    or ids[0] != session_id or len(set(ids)) != len(ids)
                    or ids[:len(binding.lineage)] != list(binding.lineage)
                    or binding.current_target != binding.lineage[-1]
                    or binding.legacy_session_id != session_id and session_id != local_session_id(
                        binding.profile_id, binding.principal_id, binding.request_id)):
                raise bad()
            for index, row in enumerate(rows):
                meta = row['metadata']
                started = datetime.fromisoformat(row['started_at'])
                ended = row['ended_at']
                reason = meta.get('end_reason')
                if (started.utcoffset() is None
                        or reason is not None and type(reason) is not str
                        or ended is None and reason is not None):
                    raise bad()
                if ended is not None and datetime.fromisoformat(ended).utcoffset() is None:
                    raise bad()
                if (not _owned_row(row, owner, adopted_legacy=index == 0 and binding.legacy_session_id == session_id)
                        or 'original_compression_cells' in row
                        or (meta.get('session_key'), meta.get('chat_id'), meta.get('user_id')) != (
                            binding.route, session_id, binding.principal_id)
                        and not (index == 0 and binding.legacy_session_id == session_id
                                 and _legacy_identity(meta, binding, session_id))
                        or type(row['runtime_revision']) is not int or not 0 <= row['runtime_revision'] < 2**63):
                    raise bad()
                if index and row.get('parent_session_id') != ids[index-1]:
                    raise bad()
                if index and (row.get('source') in ('tool', 'subagent')
                              or meta.get('created_source') in ('tool', 'subagent')):
                    raise bad()
                if index < len(rows)-1 and (meta.get('end_reason') != 'compression' or row['ended_at'] is None):
                    raise bad()

            grant = source['adopted_lineage']
            if grant is not None and (type(grant) is not list or any(type(s) is not str for s in grant)):
                raise bad()
            proposed = canonical_json(dict(saved, lineage=ids, entry=dict(saved['entry'], session_id=ids[-1])))
            return cls(raw, value['cut'], binding, proposed, tuple(rows), grant == ids)
        except AuthorityRefusal:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError) as exc:
            raise bad() from exc

    @property
    def due(self):
        return (len(self.sessions) > 1 and self.sessions[-1]['ended_at'] is None
                and (not self.qualified or len(self.binding.lineage) != len(self.sessions)))

    def current_record(self):
        if self.due or len(self.sessions) > 1 and not self.qualified:
            raise AuthorityRefusal('storage_unavailable')
        return session_record(self.sessions[-1])


def observe(adapter, session_id, *, epoch, typed_epoch: bool = False):
    extra = {'typed_epoch': True} if typed_epoch else {}
    return AdoptionCut.decode(adapter.adoption_read(session_id, epoch=epoch, **extra), adapter.owner, session_id)


def adopt(transaction, adapter, *, epoch, session_id, expected, typed_epoch: bool = False):
    extra = {'typed_epoch': True} if typed_epoch else {}
    with transaction._lock:
        transaction.ensure_open(write=True)
        for attempt in range(4):
            cut = observe(adapter, session_id, epoch=epoch, typed_epoch=typed_epoch)
            transaction.ensure_open(write=True)
            if cut.binding != expected or not cut.due:
                return
            try:
                ack = adapter.adopt(session_id, epoch=epoch, receipt=cut.proposed,
                                    expected_receipt=cut.raw, expected_cut=cut.cut, **extra)
            except AuthorityRefusal as exc:
                if attempt == 3 or not proven_conflict(exc):
                    raise
                continue
            if (type(ack) is not dict or ack.keys() != {'receipt', 'target_session_id', 'runtime_revision'}
                    or ack['receipt'] != cut.proposed or ack['target_session_id'] != cut.sessions[-1]['id']
                    or type(ack['runtime_revision']) is not int
                    or ack['runtime_revision'] != cut.sessions[0]['runtime_revision'] + 1):
                raise bad()
            return
