# Aurora-only core persistence cutover (work in progress)

## Required invariant

Ordinary production operations must never select, create, or silently fall back
to a local SQLite store when Aurora is unavailable. Unknown publication outcomes
must never authorize a second execution. Unit-test oracles, explicit retained
migration sources, browser product databases and user-selected documents are
separate boundaries, not production fallback exceptions.

This branch is not ready to merge until the whole-tree SQLite guard passes,
independent exact-head review approves, required CI is green, and the normal
core updater deployment has been verified. The guard intentionally has no
baseline of operational production imports.

## Implemented mechanism

- `persistence_assembly` defaults unconfigured production homes to Aurora and
  rejects explicit SQLite provider/file assembly outside active pytest tests.
- Aurora's physical-owner opt-out retains remote label operations, but formerly
  local coordination repositories refuse. No auxiliary SQLite backend is assembled.
- Former local Aurora repositories and SQL callback graph evaluators are moved
  into `tests/persistence/aurora/legacy` as explicit parity oracles. CP workers
  inherit SQL-free payload wrappers, not the old local implementation.
- Sealed retained-origin inspection uses an explicit read-only migration source;
  it has no writer, schema initializer or empty-memory source fallback.
- Responses and runs use versioned JSON documents in existing owner-scoped CP
  metadata. Initial absent-key insertion uses metadata snapshot revision CAS;
  subsequent mutations use per-key CAS. Only definite CAS losses recompute a
  pure reducer. Lost acknowledgements escape without replay.
- Creation-receipt codecs, tolerant model-config decoding, retained metadata
  key vocabulary, route-fence identities, request identity derivations and pure
  message rules live in neutral contract modules. Aurora and test SQLite consumers
  import these helpers directly; their former backend-only definitions are deleted.
  A subprocess import tripwire qualifies these modules without loading SQLite.
- API run statuses publish through one adapter-owned serial worker lane. A short
  lock orders detached local snapshots with worker callbacks; network work never
  runs under this lock. Terminal events and durability-sensitive reads await the
  matching publication barrier. An uncertain write fences later writes for that
  run without retry, compensation, or an effect on unrelated runs.
- Terminal outcomes are sealed against late callbacks and cancellation rewrites;
  SSE reflects the acknowledged outcome. Shutdown drains accepted publications
  before closing run storage, and its whole off-loop close chain survives waiter
  cancellation. Cold routed Responses-store acquisition is also off-loop, fenced
  after disconnect; cancellation during stream construction abandons its agent.
- Run admission reservations, keyed lookup and cold status/ownership reads are
  awaited off the event loop. A queued reservation with a live owner but no
  execution task is not accepted as proof of admission: exact retries return a
  retryable `admission_outcome_unknown` without deleting or re-reserving the key.
  Typed CP read/write failures return the existing store-error response.
- API document identity is physical install plus canonical profile home. Runs
  additionally retain their authenticated request scope inside the document.
- An existing legacy API source without a destination document refuses access,
  including reads. No historical source is silently abandoned. This branch does
  not perform historical backfill or delete source files.

- Model-routing allocation and peek now require Aurora configuration before any
  directory creation or engine acquisition. Custom paths and disabled selectors
  are refusals, not local-store requests. The historical allocator is an explicit
  unit-test oracle; CP planner/prepare/CAS behavior is unchanged.
- Legacy local-board managed admission, claim proof, submitter watchers and result
  publication are retired. Frozen local policies refuse before execution; pinned
  local DB carriers cannot be reinterpreted as remote retry authority. Ordinary
  managed turns retain their workspace, route and author propagation.
- Blocking-call diagnostics now wrap the real Aurora transport request instead of
  importing the removed SQLite holder. Legacy guard/board implementations live
  only in explicit test oracles. The oversized Kanban oracle is split by domain,
  preserving its late-bound patchable test surface without production imports.
- Runtime error consumers use the persistence taxonomy instead of importing a
  driver merely to inspect chained errors. Storage refusals never quarantine a
  spool row as an invalid value; typed remote corruption/busy failures retain the
  dashboard's unavailable-versus-empty distinction.
- Obsolete SQLite compatibility exports, startup preloads and journal conversion
  entry points no longer resolve the deleted support/backend modules. Process
  holder descriptions are backend-neutral.

## Verification boundary and remaining work

The test suite includes concurrent distinct-handle reservations, immutable
fingerprints, retention, reopening, unknown acknowledgement outcomes, unrelated
metadata preservation, explicit memory-fallback refusal and production selector
subprocess checks. Gateway unit tests inject isolated document fixtures; they
are not evidence of a deployed PostgreSQL endpoint. Existing CP repository tests
retain their independent SQLite transaction oracles under the test tree.

The copied CP #525 engine scanner and behavior controls are installed under
`scripts/check_sqlite.py` and `tests/scripts/test_sqlite_guard.py`. Its whole-tree
scan still finds legacy imports in auxiliary runtime ledgers, plugin storage and
local maintenance paths. The backend itself is retained under tests only. These must be removed or moved into genuinely test/migration-only
paths; do not allowlist operational modules to manufacture a green result.
Some non-Python diagnostic strings are conservatively reported by this scanner;
classify them separately from actual engine access without weakening the Python
import guard.

A separate disposable PostgreSQL 16.16 / real CP HTTP run passed against CP
`aaabb7f8a1a07b3fd3b726bb84bcda8dd8ece7ed`. The executable probe is
`scripts/ci/smoke_api_aurora_stores.py`: it exercised two concurrent cold-handle
reservations (one created, one reused), tenant isolation, completed-status
reopening, a 1,048,578-character response including Unicode/escaped NUL,
immutable model identity, body deletion and a local-engine connection audit
tripwire (zero connections). The fixture explicitly prepared a private owner;
this does not qualify automatic production-home initialization or deployment.
Invoke it via `bash scripts/run-in-hermes-env python3 -m
scripts.ci.smoke_api_aurora_stores --url <isolated-loopback-CP> --home
<prepared-disposable-home>` with fixture-only client credentials. The probe does
not provision scopes and must never be pointed at a tunnel to production.

Before landing, finish removal of remaining runtime SQLite dependencies and
neutral-helper extraction, and reconcile subprocess fixtures with the Aurora-only
production default. The new publication/cancellation regressions and retained
codec import tripwire supplement, but do not replace, full exact-head review and
green CI. The initial adapter-construction path must also be checked separately
from the qualified cold routed-store acquisition path. Use the normal
`hermes-core-update.service` deployment only after the guard and CI are green.
No worker-daemon, mods repository, or CP remote-epoch-auth changes belong here.
