"""Explicit refusal: completion authority exists only on the control plane."""
from typing import Any, Mapping, NoReturn

from persistence.authority.completions import (
    CardSnapshot, CurrentRunAttachment, CurrentRunCredential, CurrentRunLease,
    CompletionCapabilities, CompletionReceipt, CompletionStatus, OwnerCredential, OwnerView,
    ReconciledTerminal, RegisteredOwner, TerminalBinding, TerminalEnrollment, TerminalPayload,
    StructuralAskWitness, StructuralAskRead, StructuralAskCompensation,
)
from persistence.core.errors import CapabilityUnsupported
from .._backend import register_repository


def _unsupported(verb: str) -> NoReturn:
    raise CapabilityUnsupported(f"sqlite:completions.{verb}")


class UnsupportedCompletions:
    def __init__(self, store: Any) -> None:
        pass

    def card_snapshot(self, *, store_id: str, session_id: str, card_id: str) -> CardSnapshot:
        _unsupported("card_snapshot")

    def attach_current_run(self, *, store_id: str, session_id: str, card_id: str,
                           job_id: str, credential: CurrentRunCredential,
                           expected_card_version: int) -> CurrentRunAttachment:
        _unsupported("attach_current_run")

    def current_run_attachment(self, *, store_id: str, session_id: str, card_id: str,
                               job_id: str) -> CurrentRunLease | None:
        _unsupported("current_run_attachment")

    def transfer_current_run(self, *, store_id: str, session_id: str, card_id: str,
                             job_id: str, credential: CurrentRunCredential,
                             expected_card_version: int,
                             expected_attachment: CurrentRunLease) -> CurrentRunLease:
        _unsupported("transfer_current_run")

    def create_structural_ask(self, *, store_id: str, session_id: str, card_id: str,
                              job_id: str, request_key: str, payload_json: str,
                              credential: CurrentRunCredential,
                              expected_card_version: int) -> StructuralAskWitness:
        _unsupported("create_structural_ask")

    def structural_ask(self, *, store_id: str, session_id: str, card_id: str,
                       run_id: str, job_id: str, request_key: str) -> StructuralAskRead:
        _unsupported("structural_ask")

    def compensate_structural_ask(self, *, witness: StructuralAskWitness) -> StructuralAskCompensation:
        _unsupported("compensate_structural_ask")

    def capabilities(self) -> CompletionCapabilities:
        _unsupported("capabilities")

    def get_owner(self, *, session_id: str) -> OwnerView | None:
        _unsupported("get_owner")

    def register_owner(self, *, session_id: str, runtime_id: str, expected_revision: int,
                       expected_generation: int, expected_incarnation: str | None,
                       owner_token: str | None = None, ttl_seconds: int = 300) -> RegisteredOwner:
        _unsupported("register_owner")

    def renew_owner(self, *, credential: OwnerCredential) -> OwnerView:
        _unsupported("renew_owner")

    def release_owner(self, *, credential: OwnerCredential) -> OwnerView:
        _unsupported("release_owner")

    def admit(self, *, session_id: str, producer_id: str, payload: Mapping[str, Any]) -> CompletionReceipt:
        _unsupported("admit")

    def get(self, *, producer_id: str) -> CompletionStatus | None:
        _unsupported("get")

    def pending(self, *, credential: OwnerCredential) -> tuple[CompletionStatus, ...]:
        _unsupported("pending")

    def claim(self, *, credential: OwnerCredential, producer_id: str, claim_id: str) -> CompletionStatus:
        _unsupported("claim")

    def ack(self, *, credential: OwnerCredential, producer_id: str, claim_id: str) -> CompletionStatus:
        _unsupported("ack")

    def enroll_terminal(self, *, enrollment: TerminalEnrollment) -> TerminalBinding:
        _unsupported("enroll_terminal")

    def reconcile_terminal(self, *, enrollment: TerminalEnrollment, receipt_id: str,
                           payload: TerminalPayload) -> ReconciledTerminal:
        _unsupported("reconcile_terminal")

    def get_receipt(self, *, card_id: str, receipt_id: str) -> ReconciledTerminal | None:
        _unsupported("get_receipt")


register_repository("completions", UnsupportedCompletions)