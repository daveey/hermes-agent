"""Exact CP completion routes; no client-side ownership decisions or SQL fallback."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from typing import Any, Literal, Mapping, TypeVar, get_args, get_origin, get_type_hints
import types
from uuid import UUID

from ..authority.completions import (
    CardSnapshot, CurrentRunAttachment, CurrentRunCredential, CurrentRunLease,
    ClaimedCompletion, CompletionCapabilities, CompletionReceipt, CompletionRepository,
    CompletionStatus, OwnerCredential, OwnerView, ReconciledTerminal, RegisteredOwner,
    StructuralAskWitness, StructuralAskRead, StructuralAskCompensation,
    TerminalBinding, TerminalEnrollment, TerminalPayload,
)
from ..core.errors import AuthorityRefusal, NotFound, PermanentStoreError
from ._base import UnsupportedRepository
from ._card_completions import snapshot
from ._transport import quote

T = TypeVar("T")


def _matches(value: Any, annotation: Any) -> bool:
    origin = get_origin(annotation)
    if origin is Literal:
        return value in get_args(annotation)
    if origin is types.UnionType:
        return any(_matches(value, arg) for arg in get_args(annotation))
    return type(value) is annotation


def _parse(model: type[T], value: Any) -> T:
    """Refuse malformed wire values rather than coercing nulls or false into identities."""
    if not isinstance(value, dict):
        raise PermanentStoreError(f"aurora completions: invalid {model.__name__}")
    hints = get_type_hints(model)
    if set(value) != set(hints):
        raise PermanentStoreError(f"aurora completions: invalid {model.__name__} fields")
    for name, annotation in hints.items():
        if not _matches(value[name], annotation):
            raise PermanentStoreError(f"aurora completions: invalid {model.__name__}.{name}")
    return model(**value)


def _lease(value: Any, *, scope: tuple[str, str, str, str, str]) -> CurrentRunLease:
    if not isinstance(value, dict):
        raise PermanentStoreError("aurora completions: invalid current-run lease")
    result = _parse(CurrentRunLease, {
        **value,
        "origin": _parse(CurrentRunAttachment, value.get("origin")),
        "current": _parse(CurrentRunAttachment, value.get("current")),
    })
    try:
        UUID(result.attachment_id)
    except ValueError as exc:
        raise PermanentStoreError("aurora completions: invalid attachment identity") from exc
    for attachment in (result.origin, result.current):
        actual_scope = (attachment.store_id, attachment.profile_name, attachment.session_id,
                        attachment.card_id, attachment.job_id)
        if actual_scope != scope or attachment.card_version < 0:
            raise PermanentStoreError("aurora completions: foreign current-run lease")
    if result.origin.card_version > result.current.card_version:
        raise PermanentStoreError("aurora completions: invalid current-run lease version")
    return result


def _status(value: Any, *, executable: bool = False) -> CompletionStatus:
    if not isinstance(value, dict):
        raise PermanentStoreError("aurora completions: invalid status")
    data = dict(value)
    receipt = _parse(CompletionReceipt, data.pop("receipt", None))
    has_payload = executable and "payload" in data
    payload = data.pop("payload") if has_payload else None
    status = _parse(CompletionStatus, {**data, "receipt": receipt})
    if has_payload:
        if not isinstance(payload, dict) or status.state != "claimed":
            raise PermanentStoreError("aurora completions: non-executable claim payload")
        return ClaimedCompletion(receipt, status.state, status.claim_id, payload)
    if executable and status.state != "acked":
        raise PermanentStoreError("aurora completions: missing claim payload")
    return status


def _payload(payload: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    try:
        # Round trip freezes the caller's input snapshot and exactly matches CP numeric semantics.
        raw = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False)
        snapshot = json.loads(raw)
        canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False, allow_nan=False)
        return snapshot, hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except (TypeError, ValueError) as exc:
        raise AuthorityRefusal("invalid_payload") from exc


def _payload_string(payload_json: str) -> tuple[str, str]:
    # CP digests the JSON string itself, retaining every UTF-8 payload byte.
    raw = json.dumps(payload_json, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return payload_json, hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _structural_witness(value: Any, *, scope: tuple[str, ...]) -> StructuralAskWitness:
    result = _parse(StructuralAskWitness, value)
    actual = (result.store_id, result.profile_name, result.session_id, result.card_id,
              result.run_id, result.job_id, result.request_key)
    if actual != scope or result.card_version < 0:
        raise PermanentStoreError("aurora completions: foreign structural witness")
    try:
        for identity in (result.store_id, result.run_id, result.hold_id):
            UUID(identity)
        for digest in (result.payload_digest, result.hold_digest, result.ask_digest):
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("invalid digest")
        if not result.ask_id:
            raise ValueError("missing ask")
    except ValueError as exc:
        raise PermanentStoreError("aurora completions: invalid structural witness") from exc
    return result


class AuroraCompletions(UnsupportedRepository):
    _name = "completions"
    _protocol = CompletionRepository

    def _read(self, path: str, **query: Any) -> dict[str, Any] | None:
        return self._ctx.transport.request("GET", path, query={"profile_name": self._ctx.profile, **query})

    def _write(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        self._ctx.require_writable()
        out = self._ctx.transport.request("POST", path, body={"profile_name": self._ctx.profile, **body},
                                          missing=lambda: NotFound("completion", path))
        if out is None:
            raise PermanentStoreError("aurora completions: missing mutation result")
        return out

    def capabilities(self) -> CompletionCapabilities:
        value = self._ctx.transport.request("GET", "/v1/completion-capabilities",
                                            query={"card_authority": "true", "current_run_transfer": "true", "structural_ask_requests": "true"})
        # Older CPs advertise neither feature; do not invent authority from a route 404.
        if isinstance(value, dict):
            value = {"coherent_card_snapshot_v1": False, "current_run_attachment_v1": False,
                     "current_run_transfer_v1": False, "structural_ask_requests_v1": False, "store_id": None, **value}
        return _parse(CompletionCapabilities, value)

    def card_snapshot(self, *, store_id: str, session_id: str, card_id: str) -> CardSnapshot:
        out = self._read(f"/v1/cards/{quote(card_id)}/completion-snapshot",
                         store_id=store_id, session_id=session_id)
        return snapshot(out, store_id=store_id, profile_name=self._ctx.profile,
                        session_id=session_id, card_id=card_id)

    def attach_current_run(self, *, store_id: str, session_id: str, card_id: str,
                           job_id: str, credential: CurrentRunCredential,
                           expected_card_version: int) -> CurrentRunAttachment:
        out = self._write(f"/v1/cards/{quote(card_id)}/current-run-attachments", {
            "store_id": store_id, "session_id": session_id, "job_id": job_id,
            "expected_card_version": expected_card_version, **asdict(credential),
        })
        result = _parse(CurrentRunAttachment, out)
        expected = CurrentRunAttachment(store_id, self._ctx.profile, session_id, card_id,
                                       job_id, credential.run_id, credential.worker_id,
                                       expected_card_version)
        if (result.card_version < 0 or result.card_version > expected_card_version
                or replace(result, card_version=expected_card_version) != expected):
            raise PermanentStoreError("aurora completions: foreign current-run attachment")
        return result

    def current_run_attachment(self, *, store_id: str, session_id: str, card_id: str,
                               job_id: str) -> CurrentRunLease | None:
        out = self._ctx.transport.request(
            "GET", f"/v1/cards/{quote(card_id)}/current-run-attachments/{quote(job_id)}",
            query={"profile_name": self._ctx.profile, "store_id": store_id, "session_id": session_id},
            missing=lambda: AuthorityRefusal("current_run_transfer_unavailable"),
        )
        if not isinstance(out, dict) or set(out) != {"attachment"}:
            raise PermanentStoreError("aurora completions: invalid attachment readback")
        if out["attachment"] is None:
            return None
        return _lease(out["attachment"], scope=(store_id, self._ctx.profile, session_id, card_id, job_id))

    def transfer_current_run(self, *, store_id: str, session_id: str, card_id: str,
                             job_id: str, credential: CurrentRunCredential,
                             expected_card_version: int,
                             expected_attachment: CurrentRunLease) -> CurrentRunLease:
        out = self._write(f"/v1/cards/{quote(card_id)}/current-run-attachments/transfer", {
            "store_id": store_id, "session_id": session_id, "job_id": job_id,
            "expected_card_version": expected_card_version, **asdict(credential),
            "expected_attachment": asdict(expected_attachment),
        })
        result = _lease(out, scope=(store_id, self._ctx.profile, session_id, card_id, job_id))
        if (result.origin != expected_attachment.origin
                or result.current.run_id != credential.run_id
                or result.current.worker_id != credential.worker_id
                or result.current.card_version > expected_card_version):
            raise PermanentStoreError("aurora completions: foreign current-run transfer")
        return result

    def create_structural_ask(self, *, store_id: str, session_id: str, card_id: str,
                              job_id: str, request_key: str, payload_json: str,
                              credential: CurrentRunCredential,
                              expected_card_version: int) -> StructuralAskWitness:
        out = self._write(f"/v1/cards/{quote(card_id)}/structural-ask-requests", {
            "store_id": store_id, "session_id": session_id, "job_id": job_id,
            "request_key": request_key, "payload_json": payload_json,
            "expected_card_version": expected_card_version, **asdict(credential),
        })
        result = _structural_witness(out, scope=(store_id, self._ctx.profile, session_id,
                                     card_id, credential.run_id, job_id, request_key))
        _, expected_digest = _payload_string(payload_json)
        if result.payload_digest != expected_digest:
            raise PermanentStoreError("aurora completions: foreign structural payload")
        return result

    def structural_ask(self, *, store_id: str, session_id: str, card_id: str,
                       run_id: str, job_id: str, request_key: str) -> StructuralAskRead:
        out = self._ctx.transport.request("GET",
            f"/v1/cards/{quote(card_id)}/structural-ask-requests/{quote(request_key)}",
            query={"profile_name": self._ctx.profile, "store_id": store_id,
                   "session_id": session_id, "run_id": run_id, "job_id": job_id},
            missing=lambda: AuthorityRefusal("structural_ask_requests_unavailable"))
        if not isinstance(out, dict) or set(out) != {"witness", "compensated"}:
            raise PermanentStoreError("aurora completions: invalid structural readback")
        witness = None if out["witness"] is None else _structural_witness(out["witness"],
            scope=(store_id, self._ctx.profile, session_id, card_id, run_id, job_id, request_key))
        result = _parse(StructuralAskRead, {**out, "witness": witness})
        if result.compensated and result.witness is None:
            raise PermanentStoreError("aurora completions: compensation without witness")
        return result

    def compensate_structural_ask(self, *, witness: StructuralAskWitness) -> StructuralAskCompensation:
        if witness.profile_name != self._ctx.profile:
            raise AuthorityRefusal("structural_scope_mismatch")
        out = self._write(f"/v1/cards/{quote(witness.card_id)}/structural-ask-requests/compensate",
                          {"witness": asdict(witness)})
        if not isinstance(out, dict):
            raise PermanentStoreError("aurora completions: invalid compensation")
        result = _parse(StructuralAskCompensation, {**out,
            "witness": _parse(StructuralAskWitness, out.get("witness"))})
        if result.witness != witness or result.execution_authorized is not False:
            raise PermanentStoreError("aurora completions: foreign compensation")
        return result

    def get_owner(self, *, session_id: str) -> OwnerView | None:
        out = self._read("/v1/inline-owners", session_id=session_id)
        if out is None:
            return None
        if set(out) != {"owner"}:
            raise PermanentStoreError("aurora completions: invalid owner readback")
        return None if out["owner"] is None else _parse(OwnerView, out["owner"])

    def register_owner(self, *, session_id: str, runtime_id: str, expected_revision: int,
                       expected_generation: int, expected_incarnation: str | None,
                       owner_token: str | None = None, ttl_seconds: int = 300) -> RegisteredOwner:
        out = self._write("/v1/inline-owners/register", {
            "session_id": session_id, "runtime_id": runtime_id, "expected_revision": expected_revision,
            "expected_generation": expected_generation, "expected_incarnation": expected_incarnation,
            "owner_token": owner_token, "ttl_seconds": ttl_seconds,
        })
        return _parse(RegisteredOwner, {**out, "owner": _parse(OwnerView, out.get("owner"))})

    def renew_owner(self, *, credential: OwnerCredential) -> OwnerView:
        out = self._write("/v1/inline-owners/renew", asdict(credential))
        return _parse(OwnerView, out.get("owner"))

    def release_owner(self, *, credential: OwnerCredential) -> OwnerView:
        out = self._write("/v1/inline-owners/release", asdict(credential))
        return _parse(OwnerView, out.get("owner"))

    def admit(self, *, session_id: str, producer_id: str, payload: Mapping[str, Any]) -> CompletionReceipt:
        self._ctx.require_writable()
        snapshot, digest = _payload(payload)
        return _parse(CompletionReceipt, self._write("/v1/producer-completions", {
            "session_id": session_id, "producer_id": producer_id,
            "payload": snapshot, "payload_digest": digest,
        }))

    def get(self, *, producer_id: str) -> CompletionStatus | None:
        out = self._read(f"/v1/producer-completions/{quote(producer_id)}")
        return None if out is None else _status(out)

    def pending(self, *, credential: OwnerCredential) -> tuple[CompletionStatus, ...]:
        out = self._ctx.transport.request("GET", "/v1/producer-completions", query={
            "profile_name": self._ctx.profile, "session_id": credential.session_id,
            "runtime_id": credential.runtime_id, "incarnation": credential.incarnation,
        }, headers={"X-Hermes-Inline-Owner-Token": credential.owner_token},
            missing=lambda: NotFound("completion", credential.session_id))
        if out is None or set(out) != {"items"} or not isinstance(out["items"], list):
            raise PermanentStoreError("aurora completions: invalid queue")
        return tuple(_status(item) for item in out["items"])

    def claim(self, *, credential: OwnerCredential, producer_id: str,
              claim_id: str) -> ClaimedCompletion | CompletionStatus:
        return _status(self._write("/v1/producer-completions/claim", {
            **asdict(credential), "producer_id": producer_id, "claim_id": claim_id,
        }), executable=True)

    def ack(self, *, credential: OwnerCredential, producer_id: str, claim_id: str) -> CompletionStatus:
        return _status(self._write("/v1/producer-completions/ack", {
            **asdict(credential), "producer_id": producer_id, "claim_id": claim_id,
        }))

    def enroll_terminal(self, *, enrollment: TerminalEnrollment) -> TerminalBinding:
        body = asdict(enrollment)
        card_id = body.pop("card_id")
        out = self._write(f"/v1/cards/{quote(card_id)}/terminal-reconciliations/enroll", body)
        return _parse(TerminalBinding, out.get("binding"))

    def reconcile_terminal(self, *, enrollment: TerminalEnrollment, receipt_id: str,
                           payload: TerminalPayload) -> ReconciledTerminal:
        self._ctx.require_writable()
        body = asdict(enrollment)
        card_id = body.pop("card_id")
        snapshot, digest = _payload(asdict(payload))
        body.update(receipt_id=receipt_id, payload=snapshot, payload_digest=digest)
        return _parse(ReconciledTerminal, self._write(
            f"/v1/cards/{quote(card_id)}/terminal-reconciliations", body))

    def get_receipt(self, *, card_id: str, receipt_id: str) -> ReconciledTerminal | None:
        out = self._read(f"/v1/cards/{quote(card_id)}/terminal-reconciliations/{quote(receipt_id)}")
        return None if out is None else _parse(ReconciledTerminal, out)