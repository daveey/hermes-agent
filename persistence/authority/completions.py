"""Profile-bound CP completion authority; no local authority or runtime execution.

Persist owner credentials securely, claim IDs before execution, and deduplicate external
side effects by receipt_id. Capability readback describes the server, not runtime delivery.
UUIDs and timestamps remain wire strings. Nullable fences are required arguments.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Protocol, runtime_checkable

__all__ = ['CardSnapshot', 'ClaimedCompletion', 'CompletionCapabilities', 'CompletionReceipt', 'CompletionRepository', 'CompletionState', 'CompletionStatus', 'CurrentRunAttachment', 'CurrentRunCredential', 'CurrentRunLease', 'OwnerCredential', 'OwnerView', 'ReconciledTerminal', 'RegisteredOwner', 'StructuralAskCompensation', 'StructuralAskRead', 'StructuralAskWitness', 'TerminalBinding', 'TerminalEnrollment', 'TerminalOutcome', 'TerminalPayload']

CompletionState = Literal["queued", "claimed", "acked"]
TerminalOutcome = Literal["ran", "declined", "failed", "abandoned", "expired-closed"]


@dataclass(frozen=True, slots=True)
class CompletionCapabilities:
    inline_owners_v1: bool
    producer_completions_v1: bool
    terminal_reconciliations_v1: bool
    runtime_consumer: bool
    migration: str
    coherent_card_snapshot_v1: bool = False
    current_run_attachment_v1: bool = False
    store_id: str | None = None
    current_run_transfer_v1: bool = False
    structural_ask_requests_v1: bool = False


@dataclass(frozen=True, slots=True)
class OwnerCredential:
    session_id: str
    runtime_id: str
    incarnation: str
    owner_token: str = field(repr=False)
    ttl_seconds: int = 300


@dataclass(frozen=True, slots=True)
class OwnerView:
    profile_name: str
    conversation_id: str
    session_id: str
    runtime_id: str
    incarnation: str
    expires_at: str
    released: bool


@dataclass(frozen=True, slots=True)
class RegisteredOwner:
    owner: OwnerView
    owner_token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class CompletionReceipt:
    receipt_id: str
    profile_name: str
    producer_id: str
    session_id: str
    conversation_id: str
    owner_incarnation: str
    payload_digest: str
    wake_seq: int


@dataclass(frozen=True, slots=True)
class CompletionStatus:
    receipt: CompletionReceipt
    state: CompletionState
    claim_id: str | None


@dataclass(frozen=True, slots=True)
class ClaimedCompletion(CompletionStatus):
    payload: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class TerminalEnrollment:
    card_id: str
    job_id: str
    hold_id: str
    originating_run_id: str
    expected_card_version: int
    expected_current_run_id: str | None


@dataclass(frozen=True, slots=True)
class TerminalPayload:
    outcome: TerminalOutcome
    summary: str


@dataclass(frozen=True, slots=True)
class TerminalBinding:
    profile_name: str
    job_id: str
    card_id: str
    hold_id: str
    ask_id: str
    originating_run_id: str


@dataclass(frozen=True, slots=True)
class ReconciledTerminal(TerminalBinding):
    receipt_id: str
    payload_digest: str
    outcome: TerminalOutcome
    comment_id: int
    event_id: int
    state_event_seq: int
    card_version: int
    card_status: str


@dataclass(frozen=True, slots=True)
class CardSnapshot:
    """One exact CP store/session/profile cut. Revision is the card version, not a lease."""

    store_id: str
    profile_name: str
    session_id: str
    card_id: str
    revision: int
    card: Mapping[str, Any]
    runs: tuple[Mapping[str, Any], ...]
    events: tuple[Mapping[str, Any], ...]
    holds: tuple[Mapping[str, Any], ...]
    asks: tuple[Mapping[str, Any], ...]
    runs_complete: bool
    events_complete: bool


@dataclass(frozen=True, slots=True)
class CurrentRunCredential:
    run_id: str
    worker_id: str
    lease_token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class CurrentRunAttachment:
    store_id: str
    profile_name: str
    session_id: str
    card_id: str
    job_id: str
    run_id: str
    worker_id: str
    card_version: int


@dataclass(frozen=True, slots=True)
class CurrentRunLease:
    """Opaque CAS identity and immutable originating/current run bindings."""

    attachment_id: str
    origin: CurrentRunAttachment
    current: CurrentRunAttachment


@dataclass(frozen=True, slots=True)
class StructuralAskWitness:
    """Historical immutable pair, not live clearance or execution authority."""

    store_id: str
    profile_name: str
    session_id: str
    card_id: str
    run_id: str
    job_id: str
    request_key: str
    payload_digest: str
    hold_id: str
    ask_id: str
    card_version: int
    hold_digest: str
    ask_digest: str


@dataclass(frozen=True, slots=True)
class StructuralAskRead:
    witness: StructuralAskWitness | None
    compensated: bool


@dataclass(frozen=True, slots=True)
class StructuralAskCompensation:
    witness: StructuralAskWitness
    state: Literal["compensated"]
    execution_authorized: Literal[False]


@runtime_checkable
class CompletionRepository(Protocol):
    """The server is the sole authority. Reads return None only for absent readback.

    Mutations refuse on read-only handles. Check capabilities before using routes;
    a source merge does not imply a deployed migration or an active runtime consumer.
    """

    def card_snapshot(self, *, store_id: str, session_id: str, card_id: str) -> CardSnapshot: ...

    def attach_current_run(self, *, store_id: str, session_id: str, card_id: str,
                           job_id: str, credential: CurrentRunCredential,
                           expected_card_version: int) -> CurrentRunAttachment: ...

    def current_run_attachment(self, *, store_id: str, session_id: str, card_id: str,
                               job_id: str) -> CurrentRunLease | None: ...

    def transfer_current_run(self, *, store_id: str, session_id: str, card_id: str,
                             job_id: str, credential: CurrentRunCredential,
                             expected_card_version: int,
                             expected_attachment: CurrentRunLease) -> CurrentRunLease: ...

    def create_structural_ask(self, *, store_id: str, session_id: str, card_id: str,
                              job_id: str, request_key: str, payload_json: str,
                              credential: CurrentRunCredential,
                              expected_card_version: int) -> StructuralAskWitness: ...

    def structural_ask(self, *, store_id: str, session_id: str, card_id: str,
                       run_id: str, job_id: str, request_key: str) -> StructuralAskRead: ...

    def compensate_structural_ask(self, *, witness: StructuralAskWitness) -> StructuralAskCompensation: ...

    def capabilities(self) -> CompletionCapabilities: ...

    def get_owner(self, *, session_id: str) -> OwnerView | None: ...

    def register_owner(self, *, session_id: str, runtime_id: str,
                       expected_revision: int, expected_generation: int,
                       expected_incarnation: str | None, owner_token: str | None = None,
                       ttl_seconds: int = 300) -> RegisteredOwner: ...

    def renew_owner(self, *, credential: OwnerCredential) -> OwnerView: ...

    def release_owner(self, *, credential: OwnerCredential) -> OwnerView: ...

    def admit(self, *, session_id: str, producer_id: str,
              payload: Mapping[str, Any]) -> CompletionReceipt: ...

    def get(self, *, producer_id: str) -> CompletionStatus | None: ...

    def pending(self, *, credential: OwnerCredential) -> tuple[CompletionStatus, ...]: ...

    def claim(self, *, credential: OwnerCredential, producer_id: str,
              claim_id: str) -> ClaimedCompletion | CompletionStatus: ...

    def ack(self, *, credential: OwnerCredential, producer_id: str,
            claim_id: str) -> CompletionStatus: ...

    def enroll_terminal(self, *, enrollment: TerminalEnrollment) -> TerminalBinding: ...

    def reconcile_terminal(self, *, enrollment: TerminalEnrollment, receipt_id: str,
                           payload: TerminalPayload) -> ReconciledTerminal: ...

    def get_receipt(self, *, card_id: str, receipt_id: str) -> ReconciledTerminal | None: ...