"""Remote session adapter shared by local and pure CP binding repositories.

This adapter has no local store/coordination dependency. Session materialization
retains its existing separate idempotent HTTP boundary after receipt reservation.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ..core.errors import AuthorityRefusal, PermanentStoreError
from persistence.authority.receipt_codec import _row_cwd
from ..core.canonical import canonical_json
from ._base import Context
from ._transport import quote
from .coordination_cp.materialization import put_session


class BindingSessions:
    _ctx: Context | None
    _session_ctx: Context | None = None

    def _effective_session_ctx(self) -> Context | None:
        return getattr(self, "_session_ctx", None) or self._ctx

    def _check_aurora_session_ownership(self, session_id: str) -> bool:
        """Verify write permission and profile ownership before mutating local coordination state.

        Returns True if the session row already exists in Aurora for this profile, False if absent.
        """
        sctx = self._effective_session_ctx()
        if sctx is None:
            return False
        sctx.require_writable()
        owner = sctx.coordination_owner
        if owner is not None:
            # A profile label cannot distinguish physical installs/homes. The
            # authenticated read refuses foreign/unprovisioned rows and returns
            # explicit absence, without allocating an epoch or changing clocks.
            existing = sctx.transport.request(
                'POST', '/v1/coordination/runtime/sessions/read',
                body={**owner.wire(), 'session_id': session_id},
            )
            if not isinstance(existing, dict) or existing.keys() != {'session'}:
                raise PermanentStoreError('Invalid physical binding session observation')
            row = existing['session']
            if row is None:
                return False
            if (not isinstance(row, dict) or row.keys() != {'id', 'profile_name'}
                    or row['id'] != session_id or not isinstance(row['profile_name'], str)):
                raise PermanentStoreError('Invalid physical binding session observation')
            return True
        existing = sctx.transport.request("GET", f"/v1/sessions/{quote(session_id)}")
        row = (existing or {}).get("session") if isinstance(existing, dict) else None
        if isinstance(row, dict) and str(row.get("id")) == session_id:
            if row.get("profile_name") != sctx.profile:
                raise AuthorityRefusal("permission_denied", detail="session belongs to another profile")
            return True
        return False

    def _put_binding_session(self, sctx: Context, session_id: str, body: dict[str, Any], epoch: int | None) -> None:
        owner = sctx.coordination_owner
        if owner is not None:
            # The read above is not a write fence: PUT independently checks the
            # original authority and row owner in its own session transaction.
            body['physical_owner'] = {**owner.wire(), 'epoch': epoch}
            payload = {k: v for k, v in body.items() if v is not None}
            response = put_session(sctx, session_id, payload)
            require_ack = True
        elif sctx.rollback_owner is not None:
            body.update(sctx.rollback_owner_fields())
            payload = {k: v for k, v in body.items() if v is not None}
            response = put_session(sctx, session_id, payload, ensure=True)
            require_ack = True
        else:
            payload = {k: v for k, v in body.items() if v is not None}
            response = sctx.transport.request(
                "PUT", f"/v1/sessions/{quote(session_id)}", body=payload, entity_id=session_id,
            )
            require_ack = False
        if require_ack and (
            not isinstance(response, dict) or not isinstance(response.get('session'), dict)
            or response['session'].get('id') != session_id
        ):
            # A malformed acknowledgement is unknown, not authority to retry or
            # fall back. A later explicit reservation retry rechecks CP state.
            raise PermanentStoreError('Invalid physical binding materialization acknowledgement')

    def _ensure_aurora_session(
        self,
        *,
        session_id: str,
        receipt: Mapping[str, Any],
        entry: Mapping[str, Any],
        created_source: str | None = None,
        epoch: int | None = None,
    ) -> bool:
        """Persist the reserved session row in Aurora if absent. Returns True when newly created."""
        sctx = self._effective_session_ctx()
        if self._ctx is None or sctx is None:
            return False
        if self._ctx.coordination_owner is not None and (type(epoch) is not int or not 1 <= epoch < 2**63):
            raise AuthorityRefusal('invalid_params', field='epoch')
        existed = self._check_aurora_session_ownership(session_id)
        if existed and (sctx.coordination_owner is not None or sctx.rollback_owner is None):
            return False
        try:
            started_at = datetime.fromisoformat(str(entry["created_at"])).timestamp()
        except (KeyError, TypeError, ValueError) as exc:
            raise AuthorityRefusal("storage_unavailable") from exc
        policy = receipt.get("policy") or {}
        origin = entry.get("origin") or {}
        cwd = _row_cwd(policy) if "cwd" in policy else None
        metadata: dict[str, Any] = {
            "created_source": created_source or policy.get("source"),
            "user_id": receipt.get("principal_id"),
            "session_key": receipt.get("route"),
            "chat_id": origin.get("chat_id"),
            "chat_type": "dm",
            "origin": dict(origin) if isinstance(origin, Mapping) else None,
        }
        if self._ctx.relational_receipts:
            # Persist the exact caller-supplied creation policy in the new-row
            # transaction. An explicit same-request retry can finish receipt
            # publication after a disconnect; never infer it from projections.
            metadata['model_config'] = {'_primary_creation_receipt_v1': canonical_json(dict(receipt))}
        body: dict[str, Any] = {
            "source": policy.get("source"),
            "profile_name": sctx.profile,
            "model": policy.get("model"),
            "cwd": cwd,
            "started_at": started_at,
            "metadata": {k: v for k, v in metadata.items() if v is not None},
        }
        self._put_binding_session(sctx, session_id, body, epoch)
        return not existed
