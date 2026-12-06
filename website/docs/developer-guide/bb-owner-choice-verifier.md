# Private BB owner choice verifier and input adapter

`hermes_cli.kanban_bb_owner_choice.verify(choice_request_id, proof_request_id)`
accepts IDs only and independently reads the original, binding and proof child
through authenticated courier Records. It uses the installed canonical profile
and configured `bb_owner_response.source` pair; Board stamps a gateway, not a
cryptographic sending profile. The profile pin constrains the proof endpoint.
B's trusted installed producer owns enrollment and explicit native person/node
admission; this verifier does not invent a second actor registry or native identity.

The frozen result contains detached correlation, not write authority, and omits
private actor data. Live original progress results are ignored. Binding and proof
must be done; terminal originals do not qualify fresh application.

`hermes_cli.kanban_bb_owner_choice.apply(choice_request_id, proof_request_id)`
always runs that independent verifier before calling CP's private canonical
`/v1/private/bb-owner-choice/record` endpoint. Only IDs, task and frozen arguments
cross this boundary, never a caller-supplied Verified object, proof or actor.
The distinct profile-scoped secret `HERMES_CP_BB_OWNER_CHOICE_TOKEN` must be
installed by the activation owner; no global or card-publisher token fallback is
permitted. It authorizes private record/receipt only, with CP deriving the scope.
The CP adapter rechecks primary ownership, full generation and policy under the
canonical lock, atomically records comment/event/receipt without clearing any
restriction, and commits before responding. Core requires the exact public receipt
with `execution_started:false`. Recording input grants no execution permission;
existing comment waiters may still wake.

Private CLI: `hermes --run-module hermes_cli.kanban_bb_owner_choice_runtime owner
CHOICE_ID PROOF_ID` (one command line). It accepts IDs only. Usage exits 64;
unavailable/invalid evidence or a lost reply exits 3 with unknown/retryable status,
never a definitive owner refusal. It never retries transport internally. Repeated
live IDs keep the same canonical immutable operation identity. Terminal originals
never take this fresh-apply path.

Read-only recovery: `hermes --run-module hermes_cli.kanban_bb_owner_choice_runtime
receipt RECEIPT_QUERY_ID` invokes `kanban_bb_owner_choice.receipt(query_id)`.
The sole input is the frozen `bb-owner-receipt-<operation_id>` courier ID. Core
independently reads its authenticated record, validates the configured source
gateway, local owner profile/route, exact binding and declared choice, and sends
only task + frozen args to `/v1/private/bb-owner-choice/receipt` using the same
distinct principal. The query must be leased/waiting for service; its progress
result is not evidence. The source profile pin is not sender-profile evidence.
CP matches the complete stored canonical request, including its original choice
and proof IDs, in a read-only repeatable-read transaction. Core returns only the
exact persisted public receipt. Missing receipt, mismatched evidence, terminal
query or transport failure stays unknown (exit 3), never apply, automatic retry,
terminal-courier reset or a replacement operation. Recovery can read a committed
receipt even after the original choice or canonical task became terminal; it
does not re-run the original effect. Board workflow registration remains separate.

No source pin, enrollment, scoped token installation, producer or Desktop alias is
activated here. D alone owns activation/full-chain installed acceptance.

Rollback: stop new producers before consumers/downrev; retain immutable pending
IDs, proof/decision journals and canonical receipts. This prefix has no producer.
