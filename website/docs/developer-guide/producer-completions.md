# Producer completion persistence

`store.completions` implements the profile-bound `CompletionRepository` protocol in
`persistence.authority.completions`. Aurora is the sole authority; SQLite exposes
an explicitly unsupported repository. No local fallback, SQL UDF, epoch allocation,
terminal-product execution, or automatic runtime consumer is installed by this API.

Check `store.completions.capabilities()` against the deployed CP before using the
routes. The migration-backed flags are distinct from `runtime_consumer`; a source
merge does not establish either deployed capability or runtime delivery.

## Ownership and producer consumption

- `get_owner(session_id=...)` returns `OwnerView | None`.
- `register_owner(...)` requires exact revision/generation and explicit nullable
  `expected_incarnation`. It returns `RegisteredOwner`, including a secret token.
- Store the token securely before using work. `OwnerCredential` holds session,
  runtime, incarnation, token, and TTL (default 300 seconds). Both secret-bearing
  result/input types hide the token from repr; this is not encrypted storage.
- `renew_owner(credential=...)` and `release_owner(credential=...)` remain fenced.
- `admit(session_id=..., producer_id=..., payload=...)` calculates the CP canonical
  JSON SHA256 digest and returns the immutable admission receipt.
- `get(producer_id=...)` returns status or None; `pending(credential=...)` returns
  a tuple of typed statuses. The owner token travels only in the
  `X-Hermes-Inline-Owner-Token` header, never in a query string.
- Persist a UUID claim identity before `claim(credential=..., producer_id=...,
  claim_id=...)`. Deduplicate execution by receipt ID. An acked claim replay returns
  `CompletionStatus` without payload, not `ClaimedCompletion`.
- `ack(...)` uses the same credential and claim identity. Claims are not stolen or
  requeued on expiry; uncertain external effects require durable reconciliation.

UUIDs and timestamps stay strings as received on the wire. Required nullable fences
remain explicit nulls; responses are parsed into frozen dataclasses without coercing
missing/null identities into strings.

## Terminal reconciliation

Build `TerminalEnrollment(card_id, job_id, hold_id, originating_run_id,
expected_card_version, expected_current_run_id)`. The last field is required,
including when null. Call `enroll_terminal(enrollment=...)` when attaching a new
job/hold, not as a historical repair operation.

`reconcile_terminal(enrollment=..., receipt_id=..., payload=TerminalPayload(...))`
computes the digest and sends the exact binding and fences. Outcomes are `ran`,
`declined`, `failed`, `abandoned`, and `expired-closed`. `get_receipt(card_id=...,
receipt_id=...)` returns the immutable result or None. CP performs all binding,
ask/hold, version, profile and run checks atomically; the adapter never decides that
an ask can be released.

All mutations refuse on read-only handles before HTTP. Known authority conflicts
retain their wire `AuthorityRefusal.reason`. `lock_busy` and `lineage_conflict` are
`TransientStoreError` reasons suitable for bounded unchanged-request retry. Other
fences require fresh authoritative state, not blind relaxation. A transport failure
is not evidence that a mutation did not commit: retain immutable receipt and claim
identities and use authoritative readback.

## Explicit inline runtime integration

`hermes_cli.producer_completions.InlineCompletionConsumer` is the actual structured
queue drain for an inline owner. It is not a CLI-viewer registration hook: current
CLI viewers use the gateway executor and must not impersonate an inline runtime.
An embedding inline runtime supplies a concrete receipt-keyed callback:

```python
from hermes_cli.producer_completions import InlineCompletionConsumer

with InlineCompletionConsumer(store, session_id=session_id, deliver=deliver) as owner:
    # Read the current session revision/generation and owner slot from CP.
    owner.register(expected_revision=revision, expected_generation=generation,
                   expected_incarnation=incarnation)  # explicit None if absent
    owner.run(stop_event)  # durable queue polling also recovers missed wakes
    owner.close()
```

The callback receives `ClaimedCompletion`, not a synthetic user message, and must
return only after its receipt-keyed effect is durable. Credential and claim IDs
are persisted in a private mode-0600 fsynced journal under this store's profile
runtime directory, held by an exclusive process lock for the consumer lifetime.
The journal is custody only: CP alone grants ownership, checks generation/lineage,
and commits admissions/claims/ACKs. Owner credentials are not written in URLs,
reprs, task comments or telemetry.

On reconnect, enter the same journal and call `poll()`/`run()` to renew and recover.
A lost claim response replays the saved claim ID; a lost ACK retries only ACK.
If the process died during the callback, recovery raises `UncertainCompletion`
and never reexecutes it automatically. External exactly-once effects are not
promised. Unknown/replaced/expired owner credentials propagate refusal, not an
automatic takeover. For a permitted compression handoff, explicitly set the new
`session_id` and register with fresh fences and the old incarnation/token; reset
uses a new consumer/journal and never inherits ownership. Entering/exiting the
context manages local custody; `close()` explicitly releases remote ownership.
No background thread, owner registration, product execution or deployment occurs
merely by importing or constructing these APIs.