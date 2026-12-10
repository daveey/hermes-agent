# Typed relational compression adoption (Expand)

## Required invariants

The current typed local routing record is `session_binding_receipts.receipt.entry`;
its `session_key` equals the receipt's `route`. The separate indexed
`target_session_id` must change in the same transaction as those receipt bytes,
`adopted_lineage`, and the logical root's `runtime_revision`. No typed caller may
continue consulting `aurora_authority_routing` after selecting this contract.
Legacy routing and receipt stores are neither mirrored nor changed here.

A preview confers no authority. The commit revalidates its complete typed source
cut and exact saved receipt under the existing ordered scope locks, existing
owner DML advisory lock, and session row locks. That owner lock is already joined
by session/message writers; it closes continuation INSERT/DELETE phantoms. No
process exclusion, daemon stop, new fence, cell table or historical backfill is
required. The normal epoch and original-counter publication primitives remain.
No frozen `original_*.py` or `coordination_original*.py` implementation is edited.

Only an unambiguous, owner-matching compression continuation may be adopted.
Branch/reset/delegate/tool children, cycles, closed final targets, stale source,
stale receipt, stale epoch, live leases, started/unknown executions and pending
queued admissions refuse without partial writes. Queue refusal never cancels,
resets, moves, or replays pending work; callers must settle/cancel it using their
existing protocol before making a fresh proposal. The bounded source is typed
PostgreSQL session data, not an exact SQLite-cell cut. It must not be passed to
an exact-original mutation. The unchanged counter publisher maintains any
retained record capability or explicitly marked typed-legacy representation.

Execution uses the physical target URL, durable admission `session_id`, existing
physical FIFO, target generation, completion-note and settlement identity. There
is no logical alias FIFO. Old root-URL execution refuses after adoption; missing
or stale receipt witnesses cannot claim. Every PATCH transition into started is
refused for selected relational queues: use witnessed FIFO claim. Ordinary
unselected deployed callers keep their existing request/response shapes.

A generic receipt PUT is not adoption authority. Continuations additionally need
the server-owned `adopted_lineage`, set only by this atomic command. Generic CAS
that changes target/lineage clears that grant. Policy-only edits preserve it but
still require exact current bytes at admission/claim. Existing already-adopted
receipt bytes can be qualified against the typed source without advancing their
lineage; subsequent lineage advances must preserve the prior prefix and all
unrelated receipt/entry fields literally as JSON values.

## Endpoint and schema

POST `/v1/state/session-receipts/{logical_root}/adoption/read`

Body (strict; unknown fields refused):

    {"install_id":"...", "profile_home":"/absolute/home", "epoch":1}

Response:

    {"source":{"receipt":"<exact saved JSON text>",
               "adopted_lineage":null,
               "sessions":[<typed session rows in root-to-target order>]},
     "cut":"<opaque SHA-256 hex>"}

`original_compression_cells` is not exposed. Bounds: 100 lineage nodes, 100
children per compressed parent, 64 KiB typed source rows. The existing state
router bounds streamed request bodies to 128 KiB and receipt bytes to 64 KiB;
transactions retain 5-second statement and 1-second row-lock timeouts.
Treat `cut` as an opaque CAS witness, not a client-recomputed projection hash.

POST `/v1/state/session-receipts/{logical_root}/adoption`

Body:

    {"install_id":"...", "profile_home":"/absolute/home", "epoch":1,
     "expected_cut":"<read response cut>",
     "expected_receipt":"<read response source.receipt, exact text>",
     "receipt":"<proposed JSON receipt text>"}

The proposed value must equal the saved value except for `lineage` and
`entry.session_id`. The lineage must equal the complete observed unambiguous
chain and extend the prior prefix. The new entry target is its final session.
Same-lineage qualification is permitted only when the grant is not yet present.

Response:

    {"receipt":"<exact committed proposed text>",
     "target_session_id":"<physical target>", "runtime_revision":2}

HTTP 409 includes `detail.reason` (`revision_conflict`, `invalid_params`,
`owner_mismatch`, `storage_unavailable`, `session_busy`, `unknown_execution`,
`active_turn_lease`, epoch/counter refusals). No automatic retry after unknown
HTTP outcome: read the current exact receipt and source revision, reconcile the
observed result, and use a new cut for any genuinely new proposal.

## Suggested Core caller migration

1. Reconcile the current local receipt into the existing typed receipt endpoint.
   This stores exact configuration but does not grant continuation execution.
2. Read the new typed cut; evaluate caller policy using its labelled typed rows.
3. Propose only a lineage/entry target change (or qualify an existing lineage).
   Commit it through the single adoption endpoint, never a sequence of PUTs.
4. Resolve local routing from the returned/read typed receipt entry. Enqueue and
   claim at `/v1/sessions/{physical_target}/admissions[ /claim]` with the exact
   committed `relational_receipt`, physical owner and epoch. Preserve that physical
   target for idempotent replay, note append, return-claim and settlement.
5. Keep existing native turn-lease and execution fences. A failed/refused adopt
   does not authorize routing elsewhere, clearing unknown work or dropping locks.

The parent Core caller-cutover card owns integration/fleet migration. This CP
Expand change does not select any live caller or retire any legacy endpoint.

## Acceptance

`tests/test_relational_adoption.py` exercises real PostgreSQL/HTTP source and
receipt conflicts, existing adopted lineages, physical FIFO/return/note/settle,
policy/owner/branch/ambiguity/epoch/lease/unknown/queue refusals, one-winner CAS,
rollback after receipt write, and old/new MVCC visibility. Keep unchanged
relational-state/receipt and deployed-worker/direct-cutover compatibility suites.
Merge only after independent review and exact-head required CI; deploy via the
canonical serialized `scripts/deploy` and verify loaded SHA/health/readiness.
Historical imports and long soaks are not prerequisites.
