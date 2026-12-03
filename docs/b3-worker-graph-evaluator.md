# Worker graph evaluator — source-only prerequisite

`source_only=true`, `activation_authorized=false`.

`persistence.aurora._worker_graph.transition(remote, fn, *, write)` is a restricted
SQL callback primitive for CP123, not a `LocalCoordination` replacement. Merely
importing it selects no backend and reads no environment/configuration or local
file. No existing caller is switched. There is no provisioner, importer, disk
mirror, shadow ledger or cache. The remote is explicitly supplied by its owner;
its `call(method, path, **body)` contract is the existing B3 auxiliary call shape.
Fresh origin/main did not contain the draft `_delegations.py`/`_auxiliary.py`, so
this helper reuses the same ephemeral SQL/CAS approach without importing or
adopting the unreviewed draft's caller changes.

## Coherent cut

The authoritative wire is control-plane
`docs/b3-worker-coordination-graph.md` at CP commit
`303f88298782c37dcb2703cc9fd0fde47b18a036` (reviewed source
`12632a3e82a78741f28caf5ee1ab9370afc3b2ec`). POST `worker-graph/read`
returns all four snapshots and revisions; POST `worker-graph/replace` takes the
same snapshots and `expected_revisions`. Every ACK clock must be exactly old+1.
No request is made to a single-domain ledger or metadata endpoint. Lock ordering
Metadata → Authority → existing PairedLedger → Workers belongs to that CP
transaction; this client cannot reproduce those locks with separate HTTP calls.

The thirteen original tables are `coordination` (only `state_meta` namespace),
`state_meta`, `binding_targets`, `gateway_routing`, `routing_peers`,
`runtime_epoch`, `async_delegations`, `resumable_subagents`,
`worker_executions`, `worker_receipts`, `session_turn_leases`,
`compression_locks`, `session_handoffs`. Exactly one JSON string layer wraps
unwrapped CP metadata values in `coordination`; authority `state_meta` is nullable
raw TEXT. Insertion/extraction preserves received order via SQLite rowid, including
composite receipt/routing keys, nulls, signed BIGINTs, finite floats and opaque UTF8
text. CP's existing paired-ledger endpoint orders its rows by key; the evaluator
preserves the order actually received, not an unavailable earlier disk ordinal.

Malformed envelopes, invalid clocks/scalars/rows, duplicates, orphan receipts,
per-array caps (10,000; epochs one) and write-clock exhaustion refuse before the
callback. Original SQLite CHECKs, NOT NULL and receipt foreign key are enforced
by existing schema builders. Output is validated before replace. Reads over a
cap refuse rather than truncate, even though CP reads can return oversized cuts.
All evaluation is `:memory:` with temp_store MEMORY and foreign_keys ON. Read
callbacks have query_only ON. All connections close even on BaseException.

Only `AuthorityRefusal('revision_conflict')` directly caused by a real
`ControlPlaneError(status=409)` permits recomputation, bounded to four whole-cut
attempts. Old results are discarded. Transport errors, other statuses/reasons,
and malformed/unknown ACKs never replay. Write results return only after a valid
four-clock ACK. Callbacks must not emit external effects; they must not return
lazy cursors/connections. This contract is caller responsibility, not a Python
sandbox. An arbitrary malicious callback can defeat Python object restrictions.

## SQL boundary

This primitive deliberately supports only audited graph closures. Unknown tables,
foreign databases, PRAGMA changes, schema mutation, scripts, alternate cursor
factories and file/extension functions refuse. Existing idempotent CREATE TABLE
IF NOT EXISTS for already-present graph tables is permitted, but DROP/ALTER and
unported CREATEs are not. Schema probes for unported tables refuse rather than
reporting false/empty. The original `table_exists` query is admitted only for graph
names. Coordination queries use an explicit narrow SQL shape allowlist for the
existing state_meta closures; arbitrary equivalent SQL may refuse. In particular
non-state_meta namespace reads and empty no-op writes refuse. INSERT admission
matches the complete statement: a single VALUES row with a literal `state_meta`
(or a checked bound namespace), literal/bound key and value, and only the existing
`ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value` suffix. Ordinary
INSERT and INSERT OR REPLACE are supported. Expressions, nested SELECTs, multiple
rows, RETURNING and other conflict/no-op branches refuse even when dormant.
Cached statements are reauthorized with every parameter set, including executemany.
In restricted callbacks, every empty executemany batch (including exhausted
iterators) conservatively raises sqlite3.DatabaseError, translated by transition
to a typed PersistenceError. No bindings exist to authorize and no dummy statement
is executed. This applies equally to connection and cursor entry points, even
for otherwise supported SQL or a previously authorized cached statement. Internal
unrestricted snapshot hydration still accepts empty arrays; nonempty callback
batches retain per-parameter authorization. An uncaught refusal prevents replace,
receipt publication, execution sequence/status changes and all four clock advances.
Do not use this helper to route unported LocalCoordination clients or catch refusals and
substitute empty domains.

## Offline proof boundary

The new tests run through `scripts/run_tests.sh`, with owned loopback HTTP only.
All CP URL aliases are dead-loopback; the test-owned adapter explicitly injects
its own server and is never exported to production. It executes the REAL existing
`AuroraWorkerExecutions._apply_receipt` closure, ordinary and receipted leases,
delegation dispatch/completion on the existing paired ledger, and real binding
raw-first/legacy fallback in one snapshot. Handler, epoch, assignment, generation,
digest, replay, retirement, sequence, receipt insertion and descendant finish
mutations remain inside the same evaluated cut and single replace. This is not
proof of live PostgreSQL transactions; CP123 owns that separate proof.

`python scripts/worker_graph_mutants.py --out PATH` compiles fault-injected
modules only in each pytest process, invokes the canonical runner, and records
per-mutant logs/manifests. It never edits production source. Import/collection
errors are harness failures, never kills. Run healthy selected suites afterward.
Frozen-base RED and exact execution results are delivered separately with the
source handoff, not inferred from source inspection.

## Not authorized or covered

No merge, ship, installation, deployment, activation, backfill or live Aurora
probe is performed. Independent complete-head source review remains mandatory.
Identity rekey/purge, topics, obligations, heartbeats and hosted transactions are
not represented; no feature retirement is intended. Existing installed AND loaded
old-writer exclusion, rolled-back import rehearsal, conflict-do-nothing exact
key/value/count/order parity through reviewed loaded replacement, unchanged
DB/WAL/journal for 24 hours and 14-day dated quarantine remain B3 parent gates.
This prerequisite cannot certify them or complete B3.
