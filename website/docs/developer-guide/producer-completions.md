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

## Coherent card acquisition and current-run attachment

`capabilities()` advertises `coherent_card_snapshot_v1`, `current_run_attachment_v1`,
`current_run_transfer_v1` (default false), and the persistent CP `store_id`. Older
servers yield false flags and no identity. The adapter opts into the expanded
capability wire shape with both `card_authority=true` and `current_run_transfer=true`;
legacy clients retain their original exact-field response.

`card_snapshot(*, store_id: str, session_id: str, card_id: str) -> CardSnapshot`
is available on read-only handles. Profile comes from the bound store, and all
three explicit identities are checked on the server. The session must belong to
that profile and own the card or be an actual run session of that card. The CP
uses a single read-only repeatable-read transaction for card, runs, events, holds
and asks. `revision` is the captured card version, not an execution lease or a
cross-request cache key. Each complete collection is capped at 10,000; overflow,
missing scope, missing card and unsupported storage refuse, never return healthy
empty state. Lease tokens are omitted from returned rows.

`attach_current_run(*, store_id: str, session_id: str, card_id: str, job_id: str,
credential: CurrentRunCredential, expected_card_version: int) -> CurrentRunAttachment`
atomically binds a job to the authenticated current run. `CurrentRunCredential`
holds `run_id`, `worker_id`, and a repr-hidden `lease_token`. The CP checks both
card/run tokens, current-running identity, worker, exact run session/profile,
card version, both lease expiries and the absolute run deadline while holding
canonical run/card locks. Replay rechecks the live lease and exact original
binding; it cannot revive an expired run or rebind a job. Replay after an unrelated
card revision requires the fresh exact `expected_card_version`, but returns the
original stored `card_version` unchanged. Stale expected versions still refuse.
A read-only handle refuses before HTTP. This does not renew leases, create asks/holds,
execute a command or replace explicit ended-run terminal reconciliation enrollment.

### Pending attachment transfer

`current_run_attachment(*, store_id: str, session_id: str, card_id: str,
job_id: str) -> CurrentRunLease | None` reads the binding on writable or reader
handles. Only an absent readback (HTTP 404) returns None; transport failures and
malformed or foreign-scope results raise. The frozen `CurrentRunLease` contains
`attachment_id: str` (opaque UUID CAS identity), `origin: CurrentRunAttachment`,
and `current: CurrentRunAttachment`. The original attachment shape is unchanged.
Tokens and server-private credential hashes are never exposed in this readback.

`transfer_current_run(*, store_id: str, session_id: str, card_id: str, job_id: str,
credential: CurrentRunCredential, expected_card_version: int,
expected_attachment: CurrentRunLease) -> CurrentRunLease` explicitly transfers a
pending, unenrolled, unreconciled job to a newly authenticated current run. It
requires a writable handle. CP compares every field of the expected lease,
including its UUID identity, and the exact actual card revision under lock.
Store/profile/session/card/job bindings and `origin` are immutable: transfer from
a different originating worker session is refused. Each changed lease gets a fresh
identity and immutable history. An identical-current-lease replay returns the old
result without writing, including after an unrelated revision advance, provided
`expected_card_version` is fresh and exact. A stale prior lease still refuses even
when the requested run is already current. These methods are explicitly unsupported
on SQLite and the reference backend; they perform no job lifecycle transitions.

The store identity belongs to the CP database, not the client's local path.
Persist it with a job so changing the endpoint/profile cannot silently select a
new authority. A source merge does not deploy the migration.

## Durable structural ask requests

`CompletionRepository` also exposes CP-only `create_structural_ask`,
`structural_ask` and `compensate_structural_ask`. Their frozen result types are
`StructuralAskWitness`, `StructuralAskRead`, and `StructuralAskCompensation`
from `persistence.authority.completions`. `capabilities()` opts into
`structural_ask_requests=true`; the new `structural_ask_requests_v1` flag defaults
false on old servers without changing legacy exact-field response shapes.

Freeze `request_key` and `payload_json` before creating. Call
`create_structural_ask(store_id=..., session_id=..., card_id=..., job_id=...,
request_key=..., payload_json=..., credential=CurrentRunCredential(...),
expected_card_version=...)`. First creation validates the exact live origin lease
under canonical locks and parks it through the existing hold operation. The JSON
string contains `ask` (StructuredAskInput) and optional `subreason`; the hold is
human_physical_step. Caller ask IDs, actor/authority overrides and credential
payloads refuse. Existing auto-vetter policy is retained, not bypassed: a policy
that cannot produce a human ask refuses the whole transaction with
`structural_ask_requires_vetting` and no new hold or ended run.

The key is scoped to persistent store UUID/profile; every immutable request field
binds exact session/card/origin run/job. Equal keys require byte-identical payload
strings (including whitespace/key order) and return the original pair witness.
The original lease token is used for first admission only, excluded from retained
request bytes, and not persisted by these APIs. Historical replay after expiry
is witness recovery, not renewed execution permission.

After a lost response or caller restart, use
`structural_ask(store_id=..., session_id=..., card_id=..., run_id=..., job_id=...,
request_key=...)`. It returns `StructuralAskRead(witness, compensated)`. Only an
explicit null witness is scoped absence; unsupported/failed/malformed reads refuse.
Never create another key because an old response is uncertain.

On setup failure before terminal enrollment, call
`compensate_structural_ask(witness=original_witness)`. CP checks exact immutable
origin/payload/current-successor fences and returns a historical idempotent
`StructuralAskCompensation(state="compensated", execution_authorized=False)`.
It clears only the receipted hold, withdraws only its ask, removes its human
projection and leaves the card nonrunnable, blocked for capability/setup recovery.
It cannot clear a successor/replaced payload, enroll a job, release product work,
produce a completion/execution receipt or authorize command execution. An enrolled
job refuses compensation; existing unbound-final refusal is unchanged. SQLite and
the reference backend refuse every new method explicitly. No automatic consumer,
plugin deployment or native Mac product qualification is implied.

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