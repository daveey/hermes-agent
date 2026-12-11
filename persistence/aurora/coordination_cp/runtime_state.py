"""Physical runtime's raw state_meta verbs on the ORIGINAL four-clock graph.

These operations touch no session rows. A deferred slot remains literal TEXT in
state_meta, not a second copy inside a session's JSON metadata. Cross-session
operations live in their own typed CP transactions; this is not a LocalStore.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from ...authority.runtime import StoredDeferredPick, mutation_receipt_key
from ...core.errors import AuthorityRefusal, FenceStale, StaleFenceKind
from persistence.authority.payloads import _sqlite_payload_json
from persistence.authority.metadata_keys import DEFERRED_PICK_PREFIX
from persistence.authority.metadata_keys import RETIRED_PREFIX, VIEWER_CLOSE_PREFIX
from .binding_rows import raw_delete, raw_get, raw_has, raw_put, raw_rows
from .json_extract import extract
from .subagent_rows import truth
from .transaction import CoordinationClient, GraphTransaction

_CLOSE_PATTERN = re.compile(re.escape(VIEWER_CLOSE_PREFIX).replace('_', '.'), re.IGNORECASE | re.ASCII | re.DOTALL)


def _epoch(state, value: int) -> None:
    # Runtime writes require the allocated owner epoch exactly. The historical
    # coordination reducer's check_epoch may adopt a higher value; not this API.
    rows = state.authority['epochs']
    if type(value) is not int or not rows or rows[0]['epoch'] != value:
        raise FenceStale(StaleFenceKind.STALE_EPOCH, 'authority', '')


def _payload(value: Any) -> str:
    # Reuse the existing side-effect-free payload codec, including its lone
    # surrogate escape contract; no SQLite connection or callback evaluation.
    try:
        return _sqlite_payload_json(value)
    except (TypeError, ValueError) as exc:
        raise AuthorityRefusal('invalid_params') from exc


class RuntimeState:
    """Automatic physical-owner branch of AuroraRuntime; label-only and rollback-reader APIs stay legacy."""

    def _physical_state_enabled(self) -> bool:
        session_ctx = getattr(self, '_session_ctx', self._ctx)
        return self._ctx.coordination_owner is not None and session_ctx.coordination_owner is not None

    def _state_transaction(self) -> GraphTransaction:
        ctx = self._ctx
        return GraphTransaction(CoordinationClient(ctx.transport, ctx.coordination_owner), read_only=ctx.read_only, paginated=True)

    def first_generation(self, chain, *, pinned=None, start=0):
        if not self._physical_state_enabled():
            return super().first_generation(chain, pinned=pinned, start=start)
        from .._runtime import _derive
        from .generations import first

        return first(CoordinationClient(self._ctx.transport, self._ctx.coordination_owner), _derive(chain), pinned, start)

    def pending_ledger_status(self, session_key: str) -> str | None:
        if not self._physical_state_enabled():
            return super().pending_ledger_status(session_key)
        from .._runtime_physical import pending_ledger_status

        return pending_ledger_status(self._ctx, session_key)

    def policy_picks(self, session_id: str) -> set[str]:
        if not self._physical_state_enabled():
            return super().policy_picks(session_id)
        from .policy_picks import picks_on

        return self._state_transaction().run(lambda state: picks_on(state, session_id), write=False)

    def deferred_pick(self, session_id: str) -> StoredDeferredPick | None:
        if not self._physical_state_enabled():
            return super().deferred_pick(session_id)
        stored = self._state_transaction().run(lambda s: raw_get(s, DEFERRED_PICK_PREFIX+session_id), write=False)
        return None if stored is None else StoredDeferredPick(pick=json.loads(stored), stored=stored)

    def forget_deferred_pick(self, session_id: str, *, stored: str) -> None:
        if not self._physical_state_enabled():
            return super().forget_deferred_pick(session_id, stored=stored)
        key = DEFERRED_PICK_PREFIX+session_id
        def reduce(state):
            if raw_get(state, key) == stored:
                raw_delete(state, {key})
        self._state_transaction().run(reduce, write=True)

    def replace_deferred_pick(self, session_id: str, *, stored: str, pick: Mapping[str, Any]) -> str:
        if not self._physical_state_enabled():
            return super().replace_deferred_pick(session_id, stored=stored, pick=pick)
        encoded = _payload(dict(pick))
        key = DEFERRED_PICK_PREFIX+session_id
        def reduce(state):
            if raw_has(state, key) and raw_get(state, key) == stored:
                raw_put(state, key, encoded)
        self._state_transaction().run(reduce, write=True)
        return encoded

    def mark_deferred_pick_asked(self, session_id: str, *, stored: str, confirm: str) -> None:
        if not self._physical_state_enabled():
            return super().mark_deferred_pick_asked(session_id, stored=stored, confirm=confirm)
        try:
            pick = json.loads(stored)
        except (TypeError, ValueError) as exc:
            raise AuthorityRefusal('invalid_params') from exc
        if not isinstance(pick, dict):
            raise AuthorityRefusal('invalid_params')
        self.replace_deferred_pick(session_id, stored=stored, pick={**pick, 'awaiting_confirm': confirm})

    def store_viewer_close(self, epoch: int, *, session_id: str, record: str) -> None:
        if not self._physical_state_enabled():
            return super().store_viewer_close(epoch, session_id=session_id, record=record)
        def reduce(state):
            _epoch(state, epoch)
            raw_put(state, VIEWER_CLOSE_PREFIX+session_id, record)
        self._state_transaction().run(reduce, write=True)

    def forget_viewer_close(self, epoch: int, *, session_id: str, record: str) -> bool:
        if not self._physical_state_enabled():
            return super().forget_viewer_close(epoch, session_id=session_id, record=record)
        key = VIEWER_CLOSE_PREFIX+session_id
        def reduce(state):
            _epoch(state, epoch)
            if not raw_has(state, key) or raw_get(state, key) != record:
                return False
            raw_delete(state, {key})
            return True
        return self._state_transaction().run(reduce, write=True)

    def forget_finished_viewer_closes(self, epoch: int) -> int:
        if not self._physical_state_enabled():
            return super().forget_finished_viewer_closes(epoch)
        from .finished_closes import forget_finished

        ctx = self._ctx
        ctx.require_writable()
        return forget_finished(CoordinationClient(ctx.transport, ctx.coordination_owner), epoch)

    def viewer_close(self, session_id: str) -> str | None:
        if not self._physical_state_enabled():
            return super().viewer_close(session_id)
        return self._state_transaction().run(lambda s: raw_get(s, VIEWER_CLOSE_PREFIX+session_id), write=False)

    def viewer_closes(self) -> list[tuple[str, str]]:
        if not self._physical_state_enabled():
            return super().viewer_closes()
        return self._state_transaction().run(lambda s: sorted(
            (r['key'][len(VIEWER_CLOSE_PREFIX):], r['value']) for r in raw_rows(s)
            if _CLOSE_PATTERN.match(r['key'])), write=False)

    def has_mutation_receipt(self, principal_id: str, session_id: str, request_id: str) -> bool:
        if not self._physical_state_enabled():
            return super().has_mutation_receipt(principal_id, session_id, request_id)
        for value in (principal_id, session_id, request_id):
            if not isinstance(value, str) or not value or len(value) > 1024:
                raise AuthorityRefusal('invalid_params')
        key, _ = mutation_receipt_key(principal_id, session_id, request_id, operation='model', payload={}, expected_revision=0)
        return self._state_transaction().run(lambda s: raw_has(s, key), write=False)

    def retired_session(self, session_id: str) -> bool:
        if not self._physical_state_enabled():
            return super().retired_session(session_id)
        return self._state_transaction().run(lambda s: raw_has(s, RETIRED_PREFIX+session_id), write=False)

    def expiring_retirements(self, session_ids: Sequence[str]) -> set[str]:
        if not self._physical_state_enabled():
            return super().expiring_retirements(session_ids)
        keys = {RETIRED_PREFIX+sid for sid in session_ids}
        def read(state):
            found = set()
            for row in raw_rows(state):
                if row['key'] not in keys:
                    continue
                try:
                    expires = extract(row['value'], 'expires', strict=True)
                except (TypeError, ValueError, IndexError):
                    continue
                if truth(expires):
                    found.add(row['key'][len(RETIRED_PREFIX):])
            return found
        return self._state_transaction().run(read, write=False)
