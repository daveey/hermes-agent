"""SQL-free public session bindings over the original four-clock graph.

Reservation owns one atomic coordination cut. Remote transcript materialization
retains the existing separate idempotent session adapter, never a LocalStore.
This repository is explicitly injected until the entire primary assembly exists.
"""
from __future__ import annotations

import json
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from session_rules.legacy_local import binding_names
from session_rules.local_create import same_create_retry

from ...authority.admissions import AdmissionGate, raise_gate
from ...authority.bindings import (
    ApiBinding, BindingMarks, LegacyAdoptionScan, LocalLineage, NewApiBinding,
    NewSessionBinding, ReservedBinding, SessionBinding, api_generation_id, local_session_id,
)
from ...authority.vocabulary import OwnerRule
from ...core.errors import AuthorityRefusal, PermanentStoreError
from ...core.identity import JsonValue, SessionId
from persistence.authority.metadata_keys import BINDING_PREFIX
from persistence.authority.receipt_codec import binding_record
from persistence.authority.receipt_codec import _new_receipt
from persistence.authority.metadata_keys import API_BINDING_PREFIX, API_DECLARED_PREFIX, POLICY_PREFIX
from persistence.authority.receipt_codec import _policy_target
from persistence.authority.metadata_keys import LEGACY_PREFIX
from persistence.authority.metadata_keys import RETIRED_PREFIX, VIEWER_CLOSE_PREFIX
from .._base import Context
from .._binding_sessions import BindingSessions
from .._coordination_payloads import _encode_json, _legacy_record_matches, _legacy_record_payload
from .adoption_write import adopt as adopt_original
from .binding_rows import lineage_owner, permanent_fence, raw_delete, raw_get, raw_has, raw_put, raw_rows, target
from .transaction import GraphSnapshot, GraphTransaction, fence_remote_epoch
from .worker_state import epoch as check_epoch

__all__ = ['CPBindings']


def _route(state: GraphSnapshot, route: str, encoded: str, at: float) -> None:
    row = next((r for r in state.authority['routing'] if r['scope'] == '' and r['session_key'] == route), None)
    if row is None:
        state.authority['routing'].append(dict(scope='', session_key=route, entry_json=encoded, updated_at=at))
    else:
        row.update(entry_json=encoded, updated_at=at)


def _new_target(sid: str, owner: str, source: str, route: str, at: float, **fields: Any) -> dict[str, Any]:
    return dict(session_id=sid, owner_id=owner, source=source, route=route, title=None,
                parent_session_id=None, started_at=at, ended_at=None, end_reason=None) | fields


def _receipts(state: GraphSnapshot) -> dict[str, str]:
    # Compatibility for explicit graph-only injection, not the physical Context
    # used by PRIMARY assembly. A failed physical read never enters this mode.
    found = {r['key']: r['value'] for r in raw_rows(state) if r['key'].startswith(POLICY_PREFIX)}
    for row in state.metadata['entries']:
        if row['key'].startswith(POLICY_PREFIX):
            found.setdefault(row['key'], row['value'])
    return found


def _catalog_rows(state: GraphSnapshot, *, like: bool) -> list[dict[str, Any]]:
    # These two original queries walk the binary state_meta key index, not
    # import row_order. LIKE folds only ASCII and treats the prefix's '_' as
    # one character; GLOB does neither. Both predicates stop at a literal NUL,
    # while the returned key (and its stripped suffix) remains the raw cell.
    ascii_lower = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
    found = []
    for row in sorted(raw_rows(state), key=lambda row: row['key']):
        key = row['key'].split('\x00', 1)[0]
        if like:
            prefix = key[:len(POLICY_PREFIX)].translate(ascii_lower)
            matches = len(prefix) == len(POLICY_PREFIX) and all(
                pattern == '_' or pattern == char for pattern, char in zip(POLICY_PREFIX, prefix))
        else:
            matches = key.startswith(POLICY_PREFIX)
        if matches:
            found.append(row)
    return found


class CPBindings(BindingSessions):
    def __init__(
        self,
        transaction: GraphTransaction,
        ctx: Context | None = None,
        *,
        session_ctx: Context | None = None,
    ) -> None:
        if (ctx is not None and ctx.coordination_owner is not None
                and ctx.coordination_owner != transaction.client.owner):
            raise PermanentStoreError('Binding graph and session adapter have different physical owners')
        if session_ctx is not None and session_ctx.coordination_owner is not None:
            raise ValueError('session_ctx must use unowned AuroraTransport')
        self._transaction, self._ctx = transaction, ctx
        self._session_ctx = session_ctx

    def _run_epoch_write(self, epoch: int, reducer: Any) -> Any:
        def prepare(_state):
            remote_fenced = fence_remote_epoch(self._transaction, self._session_ctx, epoch, write=True)
            def wrapped(state):
                if not remote_fenced:
                    check_epoch(state, epoch, write=True)
                return reducer(state)
            return wrapped
        return self._transaction.run_prepared(prepare, write=True)

    def reserve(self, *, epoch: int, binding: NewSessionBinding,
                client_request: Mapping[str, JsonValue] | None = None, owner: OwnerRule | None) -> ReservedBinding:
        del owner
        if client_request is None and binding.policy.get('client_env_json') is not None:
            raise AuthorityRefusal('invalid_params')
        request = dict(client_request) if client_request is not None else {}
        encoded = _encode_json(_new_receipt(binding))
        receipt = json.loads(encoded)
        sid, route = receipt['session_id'], receipt['route']
        key = POLICY_PREFIX+sid
        def reduce(state):
            if raw_has(state, key):
                try:
                    saved = json.loads(raw_get(state, key))
                    same = all(saved[k] == receipt[k] for k in ('profile_id', 'principal_id', 'request_id', 'session_id', 'route'))
                    same = same and same_create_retry(saved['policy'], receipt['policy']['request_json'], request)
                except (ValueError, TypeError, KeyError) as exc:
                    raise AuthorityRefusal('storage_unavailable') from exc
                if not same:
                    raise AuthorityRefusal('invalid_params')
                return saved, False
            if raw_has(state, RETIRED_PREFIX+sid):
                raise AuthorityRefusal('not_found')
            if 'legacy_session_id' not in receipt and target(state, sid) is not None:
                raise AuthorityRefusal('storage_unavailable')
            if any(r['scope'] == '' and r['session_key'] == route for r in state.authority['routing']):
                raise AuthorityRefusal('admission_conflict')
            if 'legacy_session_id' in receipt:
                legacy = str(receipt['legacy_session_id'])
                if legacy != sid:
                    raise AuthorityRefusal('invalid_params')
                fields = dict(session_id=sid, profile_id=str(receipt['profile_id']),
                              principal_id=str(receipt['principal_id']), legacy_session_id=legacy)
                if raw_has(state, LEGACY_PREFIX+legacy):
                    if not _legacy_record_matches(raw_get(state, LEGACY_PREFIX+legacy), **fields):
                        raise AuthorityRefusal('admission_conflict')
                else:
                    raw_put(state, LEGACY_PREFIX+legacy, _encode_json(_legacy_record_payload(**fields)))
            at = datetime.fromisoformat(receipt['entry']['created_at']).timestamp()
            if target(state, sid) is None:
                state.authority['targets'].append(_new_target(sid, sid, receipt['policy']['source'], route, at))
            _route(state, route, _encode_json(receipt['entry']), at)
            raw_put(state, key, encoded)
            return receipt, True
        self._transaction.ensure_open(write=True)
        self._check_aurora_session_ownership(str(sid))
        saved, created = self._run_epoch_write(epoch, reduce)
        remote_created = self._ensure_aurora_session(session_id=str(saved['session_id']), receipt=saved,
            entry=saved.get('entry') or {}, created_source=binding.created_source, epoch=epoch)
        return ReservedBinding(binding=binding_record(saved), created=created or remote_created)

    def adopt_untracked_compression(self, *, epoch: int, session_id: SessionId, expected: SessionBinding) -> None:
        if self._ctx is not None and self._session_ctx is None:
            adopt_original(self._transaction, epoch=epoch, session_id=session_id, expected=expected)
            return
        # Explicit graph-only or rollback-reader fixtures cannot observe physical compression rows.
        self._run_epoch_write(epoch, lambda _s: None)

    def reset_target(self, *, epoch: int, parent_session_id: SessionId, entry: Mapping[str, JsonValue]) -> None:
        entry = dict(entry)
        child = str(entry.get('session_id') or '')
        if not child:
            raise AuthorityRefusal('invalid_params')
        now = time.time()
        def reduce(state):
            parent = target(state, parent_session_id)
            if parent is None or parent['end_reason'] == 'compression':
                raise AuthorityRefusal('admission_conflict')
            owner = parent['owner_id']
            if not raw_has(state, POLICY_PREFIX+owner):
                raise AuthorityRefusal('storage_unavailable')
            try:
                receipt = json.loads(raw_get(state, POLICY_PREFIX+owner))
            except (ValueError, TypeError) as exc:
                raise AuthorityRefusal('storage_unavailable') from exc
            if receipt.get('entry', {}).get('session_id') != parent_session_id:
                raise AuthorityRefusal('admission_conflict')
            for sid in sorted({owner, str(parent_session_id)}):
                statuses = {r['status'] for r in state.workers['executions'] if r['session_id'] == sid and r['status'] != 'terminal'}
                if 'unknown' in statuses:
                    raise AuthorityRefusal('unknown_execution')
                if statuses:
                    raise AuthorityRefusal('session_busy')
            lineage = list(receipt.get('lineage') or [owner])
            if child not in lineage:
                lineage.append(child)
            parent.update(ended_at=parent['ended_at'] if parent['ended_at'] is not None else now, end_reason='session_reset')
            row = target(state, child)
            if row is None:
                state.authority['targets'].append(_new_target(child, owner, parent['source'], receipt['route'], now,
                                                              parent_session_id=parent_session_id))
            else:
                row.update(owner_id=owner, route=receipt['route'])
            _route(state, receipt['route'], _encode_json(entry), now)
            raw_put(state, POLICY_PREFIX+owner, _encode_json(dict(receipt, entry=entry, lineage=lineage)))
        self._run_epoch_write(epoch, reduce)

    def end_idle(self, *, epoch: int, session_id: SessionId, target_id: SessionId, reason: str) -> int:
        now = time.time()
        def reduce(state):
            if any(r['session_id'] in (session_id, target_id) and r['status'] in ('registered', 'running', 'unknown')
                   for r in state.workers['executions']):
                return 0
            row = target(state, target_id)
            if row is None or row['ended_at'] is not None:
                return 0
            row.update(ended_at=now, end_reason=reason)
            return 1
        return self._run_epoch_write(epoch, reduce)

    def bind_api(self, *, epoch: int, binding: NewApiBinding, gate: AdmissionGate = None,
                 walked_from: SessionId | None = None) -> None:
        receipt = dict(binding.receipt)
        def prepare(observed):
            remote_fenced = fence_remote_epoch(self._transaction, self._session_ctx, epoch, write=True)
            if not remote_fenced:
                check_epoch(observed, epoch, write=False)
            raise_gate(gate)
            def wrapped(state):
                if not remote_fenced:
                    check_epoch(state, epoch, write=True)
                return reduce(state)
            return wrapped
        def reduce(state):
            sid = binding.session_id
            if raw_has(state, RETIRED_PREFIX+sid):
                raise AuthorityRefusal('not_found')
            if walked_from:
                generation = 0
                while (passed := api_generation_id(walked_from, generation)) != sid:
                    key = RETIRED_PREFIX+passed
                    if not raw_has(state, key):
                        raise AuthorityRefusal('chain_moved')
                    raw_put(state, key, permanent_fence(raw_get(state, key)))
                    generation += 1
            key = API_BINDING_PREFIX+sid
            if raw_has(state, key):
                saved = json.loads(raw_get(state, key))
                if saved.get('storage_source', 'api_server') != binding.storage_source:
                    raise AuthorityRefusal('permission_denied')
                if binding.declared_key and saved.get('declared_key') != binding.declared_key:
                    raise AuthorityRefusal('admission_conflict')
                return
            if binding.declared_key:
                declared = API_DECLARED_PREFIX+binding.declared_key
                if raw_has(state, declared) and raw_get(state, declared) != sid:
                    raise AuthorityRefusal('admission_conflict')
                if not raw_has(state, declared):
                    raw_put(state, declared, sid)
            row = target(state, sid)
            if row is not None and row['source'] != binding.storage_source:
                raise AuthorityRefusal('permission_denied')
            if binding.storage_source == 'bot_room':
                if row is not None and row['title'] != binding.title:
                    raise AuthorityRefusal('admission_conflict')
                if binding.title and any(r['title'] == binding.title and r['session_id'] != sid for r in state.authority['targets']):
                    raise AuthorityRefusal('admission_conflict')
            routed = next((r for r in state.authority['routing'] if r['scope'] == '' and r['session_key'] == binding.route), None)
            if routed is not None:
                held = json.loads(routed['entry_json']).get('session_id')
                if held != sid and raw_has(state, API_BINDING_PREFIX+str(held)):
                    raise AuthorityRefusal('admission_conflict')
            if row is None:
                state.authority['targets'].append(_new_target(sid, sid, binding.storage_source, binding.route,
                                                              binding.started_at, title=binding.title))
            else:
                row.update(route=binding.route, title=binding.title if binding.title is not None else row['title'])
            _route(state, binding.route, _encode_json(dict(binding.entry)), binding.started_at)
            raw_put(state, key, _encode_json(receipt))
        self._transaction.run_prepared(prepare, write=True)

    def release_handed_off_receipts(self, *, epoch: int, lanes: frozenset[str]) -> dict[str, tuple[str, str]]:
        if self._ctx is not None and self._session_ctx is None:
            # PRIMARY may not allocate or advance an epoch during startup.
            # Enforce the same predicate inside CP's atomic authority cut.
            with self._transaction._lock:
                self._transaction.ensure_open(write=True)
                result = self._transaction.client.call('bindings/release-handed-off',
                    epoch=epoch, lanes=sorted(lanes), preserve_epoch=self._transaction.preserve_epoch)
            if (result.keys() != {'revision', 'handed_off'}
                    or type(result['revision']) is not int or not 0 < result['revision'] < 2**63
                    or not isinstance(result['handed_off'], dict)):
                raise PermanentStoreError('Invalid physical handoff acknowledgement')
            handed = result['handed_off']
            if any(not isinstance(owner, str) or not isinstance(pair, list) or len(pair) != 2
                    or any(not isinstance(value, str) for value in pair) for owner, pair in handed.items()):
                raise PermanentStoreError('Invalid physical handoff acknowledgement')
            return {owner: tuple(pair) for owner, pair in handed.items()}
        def reduce(state):
            if getattr(self._transaction.client, 'receipts', None) is not None:
                from .receipt_retirement import retire_deleted

                retire_deleted(state)
            handed = {}
            for row in sorted(raw_rows(state), key=lambda row: row['key']):
                key, raw = row['key'], row['value']
                if not key.startswith(POLICY_PREFIX):
                    continue
                try:
                    receipt = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(receipt, dict):
                    continue
                sid = _policy_target(raw)
                if not sid:
                    continue
                peer = next((r for r in state.authority['peers'] if r['session_id'] == sid), None)
                if peer and peer['session_key'] and peer['session_key'] != receipt.get('route') and peer['source'] in lanes:
                    owner = key[len(POLICY_PREFIX):]
                    raw_delete(state, {key, LEGACY_PREFIX+owner})
                    handed[owner] = (str(sid), str(peer['source']))
            return handed
        return self._run_epoch_write(epoch, reduce)

    def quarantine_receipt(self, *, epoch: int, session_id: SessionId, reason: str = '') -> bool:
        now = time.time()
        def reduce(state):
            key = POLICY_PREFIX+session_id
            if not raw_has(state, key):
                return False
            raw_put(state, 'gateway.local_policy.quarantined.v1.'+session_id,
                    _encode_json(dict(quarantined_at=now, reason=str(reason or ''), receipt=raw_get(state, key))))
            raw_delete(state, {key, LEGACY_PREFIX+session_id, VIEWER_CLOSE_PREFIX+session_id})
            return True
        return self._run_epoch_write(epoch, reduce)

    def target_has_history(self, session_id: str) -> bool:
        if self._ctx is not None:
            self._transaction.ensure_open()
            result = self._ctx.transport.request(
                'POST', '/v1/coordination/runtime/sessions/history',
                body={**self._transaction.client.owner.wire(), 'session_id': session_id},
            )
            if (not isinstance(result, dict) or result.keys() != {'has_history'}
                    or type(result['has_history']) is not bool):
                raise PermanentStoreError('Invalid physical binding history observation')
            return result['has_history']
        # Explicit graph-only fixtures have no session adapter. PRIMARY assembly
        # always supplies the real Context; a CP failure never selects this branch.
        return self._transaction.run(lambda s: any(r['session_id'] == session_id for r in s.workers['executions'])
            or any(r['parent_session_id'] == session_id for r in s.authority['targets']), write=False)

    def retained_origin(self, session_id: SessionId, *, epoch: int, source=None):
        """Positively select a reconciled closure; never reinterpret an original-read failure.

        Selection is not authorization: the *** complete cut revalidates the
        marker, raw bytes, owner, epoch and idle/queued runtime facts afterwards.
        """
        from .origin_reconciliation import PREFIX
        from .origin_restore import read

        selected = self._transaction.run(lambda state: raw_has(state, PREFIX + session_id), write=False)
        if not selected:
            return None
        if self._ctx is None:
            raise AuthorityRefusal('storage_unavailable')
        return read(self._ctx, session_id, epoch=epoch, source=source)

    def retained_origin_view(self, session_id: SessionId, *, epoch: int, source=None):
        """Fresh identity-only read for an already mounted retained origin; never a cold fallback."""
        from .origin_restore import read_view
        self._transaction.ensure_open()
        if self._ctx is None:
            raise AuthorityRefusal('storage_unavailable')
        return read_view(self._ctx, session_id, epoch=epoch, source=source)

    def receipt(self, session_id: SessionId) -> SessionBinding:
        if self._ctx is not None:
            from .._receipt_read import read_receipt

            self._transaction.ensure_open()
            raw = read_receipt(self._transaction.client, session_id)
        else:
            raw = self._transaction.run(lambda s: _receipts(s).get(POLICY_PREFIX+session_id), write=False)
        if raw is None:
            raise AuthorityRefusal('storage_unavailable')
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError('invalid receipt')
        except (TypeError, ValueError) as exc:
            raise AuthorityRefusal('storage_unavailable') from exc
        return binding_record(value)

    def local_session_ids(self) -> list[SessionId]:
        if self._ctx is None:
            return self._transaction.run(lambda s: [SessionId(k[len(POLICY_PREFIX):]) for k in _receipts(s)], write=False)
        return self._transaction.run(lambda s: [SessionId(row['key'][len(POLICY_PREFIX):])
            for row in _catalog_rows(s, like=True)], write=False)

    def list_lineages(self) -> list[LocalLineage]:
        def read(state):
            found = []
            rows = _catalog_rows(state, like=False) if self._ctx is not None else [
                {'value': value} for value in _receipts(state).values()]
            for row in rows:
                try:
                    value = json.loads(row['value'])
                except (ValueError, TypeError):
                    continue
                if isinstance(value, dict) and isinstance(value.get('session_id'), str) and isinstance(value.get('lineage'), list):
                    found.append(LocalLineage(owner=SessionId(value['session_id']),
                        lineage=tuple(SessionId(s) for s in value['lineage'] if isinstance(s, str))))
            return found
        return self._transaction.run(read, write=False)

    def binding_marks(self, session_id: SessionId, *, lineage_of: SessionId | None = None) -> BindingMarks:
        if self._ctx is not None:
            from .physical_lineage import observe

            self._transaction.ensure_open()
            return observe(self._transaction.client, lineage_of, marks_session_id=session_id).marks(session_id, lineage_of)
        # Explicit graph-only fixtures have no physical session stamp. The final
        # PRIMARY assembly supplies Context; a CP error never enters this branch.
        def read(state):
            policy, legacy = raw_has(state, POLICY_PREFIX+session_id), raw_has(state, LEGACY_PREFIX+session_id)
            owner = SessionId(lineage_owner(state, lineage_of)) if lineage_of is not None and (policy or legacy) else None
            return BindingMarks(policy=policy, legacy=legacy, lineage_owner=owner)
        return self._transaction.run(read, write=False)

    def lineage_owner(self, session_id: SessionId) -> SessionId:
        if self._ctx is not None:
            from .physical_lineage import observe

            self._transaction.ensure_open()
            return observe(self._transaction.client, session_id).owner(session_id)
        return self._transaction.run(lambda s: SessionId(lineage_owner(s, session_id)), write=False)

    def conversation_ids(self, session_id: SessionId) -> list[SessionId]:
        if self._ctx is not None:
            from .physical_lineage import observe

            self._transaction.ensure_open()
            return observe(self._transaction.client, session_id).conversation_ids(session_id)
        def read(state):
            owner = lineage_owner(state, session_id)
            try:
                lineage = json.loads(raw_get(state, POLICY_PREFIX+owner)).get('lineage')
            except (ValueError, TypeError, AttributeError):
                lineage = None
            if not isinstance(lineage, list):
                return [SessionId(session_id)]
            return [SessionId(s) for s in dict.fromkeys([owner, *(s for s in lineage if isinstance(s, str))])]
        return self._transaction.run(read, write=False)

    def validate_lineage(self, receipt: SessionBinding) -> SessionId:
        if self._ctx is not None:
            from .original_cells import observe

            self._transaction.ensure_open()
            return SessionId(observe(self._transaction.client, receipt.session_id).validate(receipt))
        if receipt.session_id != local_session_id(receipt.profile_id, receipt.principal_id, receipt.request_id):
            if not receipt.legacy_session_id or receipt.legacy_session_id != receipt.session_id:
                raise AuthorityRefusal('storage_unavailable')
            legacy_sid = receipt.legacy_session_id
            raw = self._transaction.run(lambda s: raw_get(s, LEGACY_PREFIX+legacy_sid), write=False)
            if not _legacy_record_matches(raw, session_id=receipt.session_id, profile_id=receipt.profile_id,
                principal_id=receipt.principal_id, legacy_session_id=receipt.legacy_session_id):
                raise AuthorityRefusal('storage_unavailable')
        lineage = receipt.lineage
        if not lineage or len(set(lineage)) != len(lineage) or lineage[0] != receipt.session_id or lineage[-1] != receipt.current_target:
            raise AuthorityRefusal('storage_unavailable')
        return receipt.current_target

    def compression_adoptable(self, receipt: SessionBinding) -> bool:
        self._transaction.ensure_open()
        if self._ctx is not None:
            from .original_adoption import observe

            return observe(self._transaction.client, receipt.session_id).adoptable(receipt) is not None
        # Explicit graph-only injection has no physical source predicates.
        return False

    def restorable(self, receipt: SessionBinding) -> SessionBinding:
        self._transaction.ensure_open()
        if self._ctx is not None:
            from .original_adoption import observe

            return observe(self._transaction.client, receipt.session_id).restorable(receipt)
        self.validate_lineage(receipt)
        return receipt

    def authorize_history(self, *, session_id: SessionId, profile_id: str, subject: str, may_create: bool,
                          native_transport: bool | None = None, owner: OwnerRule | None) -> bool:
        if self._ctx is not None:
            from ...core.profile_name import profile_name_at_home
            from .history_authorization import authorize, observe

            self._transaction.ensure_open()
            row, binding = observe(self._transaction.client, session_id)
            return authorize(row, binding, own_profile=profile_name_at_home(self._ctx.scope.profile_dir),
                subject=subject, may_create=may_create, native_transport=native_transport, owner=owner)
        # Explicit graph-only fixtures have no original session predicates.
        # The complete PRIMARY assembly supplies Context; errors never fall back.
        del profile_id, may_create, native_transport
        def read(state):
            if not raw_has(state, BINDING_PREFIX+session_id):
                return False
            if not binding_names(raw_get(state, BINDING_PREFIX+session_id), subject, owner):
                raise AuthorityRefusal('permission_denied')
            return True
        return self._transaction.run(read, write=False)

    def api_binding(self, session_id: SessionId) -> ApiBinding | None:
        def read(state):
            return json.loads(raw_get(state, API_BINDING_PREFIX+session_id)) if raw_has(state, API_BINDING_PREFIX+session_id) else None
        receipt = self._transaction.run(read, write=False)
        if receipt is None:
            return None
        identity = receipt.get('room_identity')
        return ApiBinding(profile_id=receipt['profile_id'], session_id=SessionId(receipt['session_id']), route=receipt['route'],
            entry=receipt['entry'], declared_key=receipt.get('declared_key'), storage_source=receipt.get('storage_source', 'api_server'),
            room_identity=tuple(identity) if identity is not None else None, room_generation=int(receipt.get('room_generation', 0)))

    def declared_session(self, declared_key: str) -> SessionId | None:
        def read(state):
            key = API_DECLARED_PREFIX+declared_key
            return SessionId(str(raw_get(state, key))) if raw_has(state, key) else None
        return self._transaction.run(read, write=False)

    def legacy_adoption_scan(self, owner: OwnerRule) -> LegacyAdoptionScan:
        self._transaction.ensure_open()
        if self._ctx is not None:
            from .legacy_scan import scan

            return scan(self._transaction.client, owner)
        # Explicit graph-only fixtures have no session source. PRIMARY assembly
        # supplies the real session Context; errors never enter this branch.
        marked = self._transaction.run(lambda s: frozenset(r['key'][len(p):] for r in raw_rows(s)
            for p in (POLICY_PREFIX, LEGACY_PREFIX) if r['key'].startswith(p)), write=False)
        return LegacyAdoptionScan(session_ids=(), marked=marked)

    def history_binding(self, session_id: SessionId) -> str | None:
        def read(state):
            key = BINDING_PREFIX+session_id
            return str(raw_get(state, key)) if raw_has(state, key) else None
        return self._transaction.run(read, write=False)

    def handoff_head(self, session_id: SessionId) -> tuple[SessionId | None, SessionId]:
        def read(state):
            owner = lineage_owner(state, session_id)
            raw = raw_get(state, POLICY_PREFIX+owner)
            current = _policy_target(raw) if raw_has(state, POLICY_PREFIX+owner) else None
            return (SessionId(owner), SessionId(current)) if current else (None, SessionId(session_id))
        return self._transaction.run(read, write=False)

    def boot_session_ids(self) -> list[SessionId]:
        self._transaction.ensure_open()
        if self._ctx is not None:
            from .boot import read as boot_ids

            return boot_ids(self._transaction.client)
        # Explicit graph-only fixtures have no original session/admission rows.
        # Complete PRIMARY assembly supplies Context; CP errors never fall back.
        def read(state):
            found = []
            for row in sorted(raw_rows(state), key=lambda row: row['key']):
                if not row['key'].startswith(POLICY_PREFIX):
                    continue
                owner = row['key'][len(POLICY_PREFIX):]
                sid = _policy_target(row['value'])
                held = target(state, sid) if sid is not None else None
                if sid is None or raw_has(state, VIEWER_CLOSE_PREFIX+owner) or held is None or held['ended_at'] is None or held['end_reason'] == 'compression':
                    found.append(SessionId(owner))
            return found
        return self._transaction.run(read, write=False)