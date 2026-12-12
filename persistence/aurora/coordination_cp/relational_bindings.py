"""Primary local receipts over per-session relational rows, never graph shadows.

Configuration is durable; FIFO work and turn leases remain in their existing
runtime repositories. Compression/reset of these roots is explicitly unsupported
until logical-to-physical FIFO routing is qualified. API bindings stay unchanged.
"""
from __future__ import annotations

import json
from typing import Any

from session_rules.local_create import same_create_retry

from ...authority.bindings import BindingMarks, LegacyAdoptionScan, LocalLineage, ReservedBinding, local_session_id
from ...core.errors import AuthorityRefusal, PermanentStoreError
from ...core.identity import SessionId
from ...authority.receipt_codec import binding_record, _new_receipt
from .._coordination_payloads import _encode_json
from .bindings import CPBindings
from .relational_receipts import RelationalReceipts
from .typed_legacy_runtime import observe
from . import relational_adoption


class RelationalBindings(CPBindings):
    def _typed_epoch_enabled(self) -> bool:
        sctx = getattr(self, '_session_ctx', None)
        return sctx is not None and sctx.coordination_owner is None

    def _receipts(self, *, write=False):
        self._transaction.ensure_open(write=write)
        if self._ctx is None or self._ctx.coordination_owner is None:
            raise AuthorityRefusal('owner_mismatch')
        return RelationalReceipts(self._ctx.transport, self._ctx.coordination_owner)

    def raw_receipt(self, session_id):
        raw = self._receipts().read(session_id)
        if raw is None:
            raise AuthorityRefusal('storage_unavailable')
        return raw

    def receipt(self, session_id):
        try:
            return binding_record(json.loads(self.raw_receipt(session_id)))
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, AuthorityRefusal):
                raise
            raise AuthorityRefusal('storage_unavailable') from exc

    def relational_local_receipt(self, session_id, *, epoch=None):
        """A positively labelled runtime observation, never exact-read fallback."""
        if self._ctx is None:
            raise AuthorityRefusal('owner_mismatch')
        raw = self.raw_receipt(session_id)
        saved = binding_record(json.loads(raw))
        if saved.session_id != session_id:
            raise AuthorityRefusal('storage_unavailable')
        if saved.legacy_session_id != session_id and saved.session_id != local_session_id(
                saved.profile_id, saved.principal_id, saved.request_id):
            raise AuthorityRefusal('storage_unavailable')
        if saved.lineage != (session_id,) or saved.current_target != session_id:
            typed_epoch = self._typed_epoch_enabled()
            if epoch is None:
                if typed_epoch:
                    from .._runtime import AuroraRuntime
                    epoch = AuroraRuntime(self._effective_session_ctx()).current_epoch()
                    if epoch is None:
                        raise AuthorityRefusal('stale_epoch')
                else:
                    from .._runtime_physical import observation
                    epoch = observation(self._ctx)['epoch']
            cut = relational_adoption.observe(self._receipts(), session_id, epoch=epoch, typed_epoch=typed_epoch)
            if cut.raw != raw:
                raise AuthorityRefusal('revision_conflict')
            return saved, cut.current_record(), raw, True
        sctx = self._effective_session_ctx()
        if sctx.coordination_owner is None:
            from .._sessions import AuroraSessions
            record = AuroraSessions(sctx).get(session_id)
            typed = False
        else:
            record, typed = observe(self._ctx, session_id).record, True
        if record is None or record.end_reason in ('compression', 'session_reset'):
            raise AuthorityRefusal('storage_unavailable')
        return saved, record, raw, typed

    def reserve(self, *, epoch, binding, client_request=None, owner):
        del owner
        adapter = self._receipts(write=True)
        if client_request is None and binding.policy.get('client_env_json') is not None:
            raise AuthorityRefusal('invalid_params')
        raw = adapter.read(binding.session_id)
        if raw is not None:
            saved = binding_record(json.loads(raw))
            if (any(getattr(saved, key) != getattr(binding, key) for key in
                    ('profile_id', 'principal_id', 'request_id', 'session_id', 'route'))
                    or not same_create_retry(saved.policy, binding.policy['request_json'], dict(client_request or {}))):
                raise AuthorityRefusal('invalid_params')
            return ReservedBinding(binding=saved, created=False)
        if binding.legacy_session_id is not None:
            return self._reserve_legacy(adapter, binding)
        encoded = _encode_json(_new_receipt(binding))
        value = json.loads(encoded)
        self._ensure_aurora_session(session_id=binding.session_id, receipt=value, entry=value['entry'],
                                    created_source=binding.created_source, epoch=epoch)
        # The materialization winner owns the creation bytes. Another exact
        # request can reach here before our PUT acknowledgement; never publish
        # independently timestamped (or conflicting-policy) candidate bytes.
        created = self.recover_creation(binding.session_id, principal_id=binding.principal_id,
            request_id=binding.request_id, request_json=binding.policy['request_json'],
            client_request=dict(client_request or {}))
        saved = self.receipt(binding.session_id)
        if not same_create_retry(saved.policy, binding.policy['request_json'], dict(client_request or {})):
            raise AuthorityRefusal('invalid_params')
        return ReservedBinding(binding=saved, created=bool(created))

    def _reserve_legacy(self, adapter, binding):
        """Publish the frozen adoption receipt for an existing receiptless legacy row.

        The row is the authority: never create one, never replace a stored receipt (the read above
        already returned any), and only a self-owned legacy id is adoptable.
        """
        if binding.legacy_session_id != binding.session_id:
            raise AuthorityRefusal('invalid_params')
        from .._sessions import AuroraSessions
        if AuroraSessions(self._effective_session_ctx()).get(binding.session_id) is None:
            raise AuthorityRefusal('storage_unavailable')
        encoded = _encode_json(_new_receipt(binding))
        created = adapter.publish(binding.session_id, encoded)
        saved = self.receipt(binding.session_id)
        if saved.session_id != binding.session_id or saved.legacy_session_id != binding.legacy_session_id:
            raise AuthorityRefusal('admission_conflict')
        return ReservedBinding(binding=saved, created=bool(created))

    def recover_creation(self, session_id, *, principal_id, request_id, request_json, client_request):
        """Finish only an explicit retry of new-row creation with retained bytes.

        This is not receipt-read fallback or legacy policy reconciliation. The
        pending value was committed with this exact new session's source record.
        """
        if self._ctx is None or self._ctx.coordination_owner is None:
            raise AuthorityRefusal('owner_mismatch')
        adapter = self._receipts(write=True)
        if adapter.read(session_id) is not None:
            return
        from .._sessions import AuroraSessions
        record = AuroraSessions(self._effective_session_ctx()).get(session_id)
        if record is None:
            return
        raw = record.model_config.get('_primary_creation_receipt_v1')
        if not isinstance(raw, str):
            raise AuthorityRefusal('storage_unavailable')
        saved = binding_record(json.loads(raw))
        if (saved.session_id != session_id or saved.principal_id != principal_id
                or saved.request_id != request_id or saved.legacy_session_id is not None
                or saved.session_id != local_session_id(saved.profile_id, principal_id, request_id)
                or saved.profile_id != self._ctx.coordination_owner.profile_home
                or saved.current_target != session_id or saved.lineage != (session_id,)
                or (record.session_key, record.chat_id, record.user_id) != (saved.route, session_id, principal_id)
                or not same_create_retry(saved.policy, request_json, client_request)):
            raise AuthorityRefusal('admission_conflict')
        return adapter.publish(session_id, raw)

    def local_session_ids(self):
        adapter, found, cursor = self._receipts(), [], None
        while True:
            items, cursor = adapter.page(after=cursor)
            found.extend(SessionId(sid) for sid, _ in items)
            if cursor is None:
                return found

    def list_lineages(self):
        return [LocalLineage(owner=sid, lineage=self.receipt(sid).lineage) for sid in self.local_session_ids()]

    def boot_session_ids(self):
        return self.local_session_ids()

    def validate_lineage(self, receipt):
        saved, _, _, _ = self.relational_local_receipt(receipt.session_id)
        if saved != receipt:
            raise AuthorityRefusal('admission_conflict')
        return saved.current_target

    def restorable(self, receipt):
        self.validate_lineage(receipt)
        return receipt

    def compression_adoptable(self, receipt):
        self.validate_lineage(receipt)
        return False

    def lineage_owner(self, session_id):
        saved = self._local_binding(session_id)
        return saved.session_id if saved is not None else SessionId(session_id)

    def conversation_ids(self, session_id):
        saved = self._local_binding(session_id)
        return list(saved.lineage) if saved is not None else [SessionId(session_id)]

    def _local_binding(self, session_id):
        """A child's stamped chat is only a hint; the owner receipt must include it."""
        adapter = self._receipts()
        raw = adapter.read(session_id)
        if raw is not None:
            return binding_record(json.loads(raw))
        sctx = self._effective_session_ctx()
        if sctx.coordination_owner is None:
            from .._sessions import AuroraSessions
            record = AuroraSessions(sctx).get(session_id)
        else:
            record = observe(self._ctx, session_id).record
        if record is None or not record.chat_id:
            return None
        root = record.chat_id
        if root == session_id:
            return None
        raw = adapter.read(root)
        if raw is None:
            return None
        saved = binding_record(json.loads(raw))
        if (saved.session_id != root or saved.profile_id != self._ctx.coordination_owner.profile_home
                or session_id not in saved.lineage):
            return None
        return saved

    def binding_marks(self, session_id, *, lineage_of=None):
        raw = self._receipts().read(session_id)
        return BindingMarks(policy=raw is not None, legacy=raw is not None and
            binding_record(json.loads(raw)).legacy_session_id is not None,
            lineage_owner=self.lineage_owner(lineage_of) if lineage_of is not None and raw is not None else None)

    def handoff_head(self, session_id):
        saved = self._local_binding(session_id)
        if saved is None:
            return None, SessionId(session_id)
        return saved.session_id, saved.current_target

    def legacy_adoption_scan(self, owner):
        del owner
        return LegacyAdoptionScan(session_ids=(), marked=frozenset(self.local_session_ids()))

    def release_handed_off_receipts(self, *, epoch, lanes):
        del epoch, lanes
        self._receipts(write=True)
        return {}

    def reset_target(self, **kwargs):
        raise AuthorityRefusal('storage_unavailable')

    def relational_compression_due(self, session_id, *, epoch):
        # A UI session need not have a local receipt. Refuse it on the read path
        # before invoking the owner/epoch-fenced adoption endpoint (HTTP 409).
        # The following atomic cut remains authoritative for actual adoption.
        self.raw_receipt(session_id)
        cut = relational_adoption.observe(
            self._receipts(), session_id, epoch=epoch, typed_epoch=self._typed_epoch_enabled(),
        )
        return cut.binding if cut.due else None

    def adopt_untracked_compression(self, *, epoch, session_id, expected):
        relational_adoption.adopt(
            self._transaction,
            self._receipts(write=True),
            epoch=epoch,
            session_id=session_id,
            expected=expected,
            typed_epoch=self._typed_epoch_enabled(),
        )

    def quarantine_receipt(self, **kwargs):
        # Do not silently delete explicit configuration after a transient refusal.
        raise AuthorityRefusal('storage_unavailable')

    def end_idle(self, *, epoch: int, session_id: SessionId, target_id: SessionId, reason: str) -> int:
        from .._sessions import AuroraSessions
        from .._transport import quote
        from .transaction import fence_remote_epoch
        from .._runtime_physical import observation

        self._transaction.ensure_open(write=True)
        sctx = self._effective_session_ctx()
        if sctx is None:
            raise AuthorityRefusal('owner_mismatch')
        sctx.require_writable()

        def prepare(_state):
            remote_fenced = fence_remote_epoch(self._transaction, self._session_ctx, epoch, write=False)

            def busy(state):
                if not remote_fenced:
                    if type(epoch) is not int or epoch < 1 or observation(sctx)['epoch'] != epoch:
                        raise AuthorityRefusal('stale_epoch')
                return any(row['session_id'] in (session_id, target_id)
                           and row['status'] in ('registered', 'running', 'unknown')
                           for row in state.workers['executions'])
            return busy

        with self._transaction._lock:
            if self._transaction.run_prepared(prepare, write=False):
                return 0
            record = AuroraSessions(sctx).get(target_id)
            if record is None or record.ended_at is not None:
                return 0
            body: dict[str, Any] = {'operation': 'end', 'end_reason': reason}
            if sctx.coordination_owner is not None:
                body['physical_owner'] = {**sctx.coordination_owner.wire(), 'epoch': epoch}
            else:
                body.update(sctx.runtime_fields())
            out = sctx.transport.request('PATCH', f'/v1/sessions/{quote(target_id)}/lifecycle-state',
                                         body=body, entity_id=str(target_id))
            if not isinstance(out, dict) or out.keys() != {'updated', 'session'} or type(out['updated']) is not bool:
                raise PermanentStoreError('Invalid idle lifecycle acknowledgement')
            row = out['session']
            identity = row.get('identity') if isinstance(row, dict) else None
            if ((row is not None and (not isinstance(identity, dict) or identity.get('id') != target_id))
                    or (out['updated'] and row is None)):
                raise PermanentStoreError('Invalid idle lifecycle acknowledgement')
            return int(out['updated'])
