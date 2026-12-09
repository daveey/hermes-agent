# Retained typed-legacy origin custody (inactive)

Required invariant: receipt policy, target/routes, physical session ownership,
admission, FIFO claim, claimed note and settlement must share one physically
fenced owner domain. Unknown executions are never replayed. A typed projection
is explicitly not a source original and cannot invent missing policy or targets.

The current modules implement observation, explicit retained-closure
reconciliation and a bounded cold-preparation verdict. They DO NOT select a
constructor, change rollback configuration, publish a live session, authorize a
turn/note or provide full origin delivery.
Do not invoke them against a live home before coherent routing/authority assembly
is installed and independently qualified. In particular, the source fence can
make an old whole-index routing save fail atomically. It must not be activated
as a standalone live migration.

Suggested mechanism (not the only permitted implementation):

1. `coordination_cp.origin_source.freeze` captures an existing singleton receipt,
   target and route plus present/absent history, legacy, retirement, close and
   route-fence markers under `LocalCoordination.write`'s SQLite `BEGIN IMMEDIATE`.
   Existing policy decoding and legacy ownership checks are reused. Missing
   targets refuse by default. Explicit `freeze(..., derive_target=True)` may
   materialize a missing auxiliary target from the validated retained policy's
   source and timezone-aware entry creation timestamp, using the same mapping as
   `AuroraBindings.reserve`. This insertion, epoch check, complete capture and
   fence commit share one SQLite transaction; any validation failure rolls back
   the insertion. Existing targets/children are never repaired or overwritten.
   This derives an auxiliary index only, never source originals or policy.
2. An immutable source custody row and SQL triggers commit before any HTTP write.
   Those triggers fence existing DML writers on independent/preopened connections,
   including inserts into absent marker keys, re-keying, new children and REPLACE.
   No source policy/target bytes are rewritten or deleted; no epoch is allocated.
3. `origin_reconciliation.publish` observes the physical target, checks destination
   compatibility, then durably records one attempted publication before dispatch.
   It uses the existing four-clock `GraphTransaction` CAS with `preserve_epoch`.
   A dedicated CP reconcile route rechecks physical owner, typed provenance,
   readiness, runtime generation/revision and unchanged exact authority epoch
   while holding the graph scopes and target row lock in one write transaction.
   The required `expected_identity` (route, principal and chat) is derived from
   the retained embedded origin, checked in core before the attempt journal,
   and compared to the physical projection again under the CP target lock.
4. The imported closure marker labels retained auxiliary provenance and carries
   its digest and source epoch. It is not a policy/source-original substitute.
   Raw retained receipt strings, targets, routes and absent marker predicates are
   preserved; conflicting destination rows are never overwritten.
5. A successful ACK is followed by exact destination readback. A lost/malformed
   ACK escapes without automatic reread or replay. A second publish refuses
   locally before any network call. Explicit `inspect` is read-only and verifies
   the marker AND complete retained closure, not the marker alone.
6. `origin_restore.read(ctx, session_id, epoch=...)` reads one fresh complete
   physical cut. It reconstructs and hashes the retained raw closure, validates
   embedded origin/runtime identity, singleton target/routes and absence markers,
   and returns a labelled `RetainedOrigin` with the decoded frozen policy. It
   refuses reset/compression ancestry in either target or runtime, foreign
   continuation, children, handoffs, non-queued/unknown admissions, active native
   or imported leases, and unfinished workers. Expiry uses the server snapshot's
   timestamp. This is cold preparation only, not an execution or source-original
   grant; the existing FIFO/claimed-note/settlement fences remain mandatory.

All three source/publication/cold boundaries share one conservative raw routing
selector. One canonical route is captured: a legacy unscoped row beside one
scoped row chooses the scoped row only after their immutable normalized identity
and security fields agree (display counters may differ). Both local source rows
remain untouched and fenced. Multiple nonempty scopes or conflicting identity
refuse. The canonical row alone is published; no destination scope is deleted.
Relevant duplicate identity keys refuse instead of choosing Python's
last duplicate or SQLite JSON1's first duplicate. Source SQL triggers inspect
every top-level session identity, including duplicate fields, so preopened old writers
cannot insert a hidden alias. Unrelated opaque/malformed routes remain untouched.
Predicate decoding honors SQLite JSON1's literal-NUL document terminator while
retaining the complete raw routing cell in the closure digest. Earlier unshipped
draft trigger definitions are deliberately not upgraded: their sealed cuts refuse
under this stricter version. No production home has activated this draft path.

There is deliberately no automatic unfreeze or retry. A crash even before HTTP
can leave a conservative attempted hold. Any future rollback/release must prove
nonpublication or perform a separately owner/epoch-fenced reverse transfer;
removing a trigger/marker by hand is not a supported recovery procedure.

Source writer boundaries: `aurora/_local.py::LocalCoordination.write` owns the
SQLite writer transaction; `_bindings.py` writes receipts/targets and
`_routing.py::replace_routing_entries` deletes/replaces a whole route scope. A
Python lock or copied file alone cannot fence old processes. The source SQL
triggers are tested through preopened independent SQLite connections rather than
assuming a gateway drain supplies custody.

Verification:

    scripts/run_tests.sh tests/persistence/aurora/test_origin_source.py \
      tests/persistence/aurora/test_origin_reconciliation.py \
      tests/persistence/aurora/test_origin_observation.py \
      tests/persistence/aurora/test_origin_routing.py \
      tests/persistence/aurora/test_origin_restore.py \
      tests/persistence/aurora/test_typed_legacy_runtime.py

The CP companion's opt-in `test_origin_core_reconciliation_composed.py` uses this
checkout via `HERMES_ORIGIN_CORE_ROOT`, authenticated TCP and disposable PostgreSQL.
It proves retained publication and controlled post-COMMIT ACK discard without
changing unknown admissions/messages/session rows. Queued positive and unknown
negative cases also exercise fresh cold preparation. It does not prove live cold
restore or the normal origin-admission/claim/note/settlement path. Those remain mandatory
before enabling this path or reporting delivery repaired.

## Explicit physical handle and selected recovery (not activation)

`open_persistence(scope, physical=True)` retains a complete existing-owner Aurora
store beside the ordinary rollback handle. Both references share backend lifetime,
not authority: `serves_same_store` rejects physical-versus-rollback handles. The
explicit mode neither changes the configured provider nor the rollback default,
creates an install identity, or allocates/translates an epoch. A SQLite-configured
home refuses this mode before assembling SQLite. Backend consumers use the same
assembly through `AuroraBackend.open_physical(scope)`.

Observe that handle's `runtime.current_epoch()` and pass the actual epoch explicitly
to `admissions.recover_selected(epoch=..., session_ids=[...])`. The latter requires
a nonempty unique list of at most 1000 literal session IDs, a physical owner and a
writable handle. CP rechecks ownership and epoch in its selected transaction.
Only selected older-epoch started admissions and unfinished workers are recovered;
same-epoch work is not process-death evidence and remains untouched. A zero result
does not authorize replay. Unknown/refused/malformed responses are never retried.

These are assembly/lifecycle primitives, not automatic selection of receipt origins.
The normal initializer still needs explicit per-session store/epoch binding and a
coherent SessionStore routing partition before this path can activate. Do not
substitute a physical handle into the global initializer: it would allocate an
epoch and recover the entire owner home.

    scripts/run_tests.sh tests/persistence/aurora/test_selected_runtime_assembly.py

## Session I/O beside execution rollback

`HERMES_AURORA_PHYSICAL_OWNER=0` keeps the ordinary handle's runtime,
admissions, coordination, bindings and transcript assembly on the rollback path.
It does not authorize label-wide session maintenance. When the selected home has
a retained `install_id`, bounded session display/listing verbs and
`maintenance.sweep_orphaned_sessions` use that exact owner and `PhysicalTransport`.
Catalogue reads exclude foreign homes, and these existing-session maintenance
writes use the original owner/epoch/revision-fenced APIs rather than generic
`PATCH /v1/sessions/{id}` (which accepts only unowned rows).

Required invariant: no owner rewrite, identity mint, epoch allocation, foreign
session adoption, or retry through label routes after a refusal. Missing epochs,
unready scopes and unsupported physical operations remain explicit refusals.
Creation (including exclusive creation), direct end/flag/recovery calls, execution
reads, configuration and
transcript writers retain the original rollback context. A label-epoch session
can still be created without any physical epoch; this is not a global sessions
repository cutover. Only the explicit display/sweep verbs in
`coordination_cp.rollback.SCOPED_VERBS` select a physical handle, and nested calls
remain on that handle. Other maintenance operations are unchanged.
Disposable homes without an identity retain legacy session I/O; malformed or
unreadable retained identities never downgrade. The target profile directory,
not the backend release slot or launch profile, supplies the owner home.

Suggested verification:

    scripts/run_tests.sh tests/persistence/aurora/test_rollback_session_owner.py

## Warm retained reads are not cold preparation

For an already mounted retained origin, `bindings.retained_origin_view` reads one
fresh physical cut and validates the same closure digest, owner, epoch, runtime
identity, singleton target/routes and topology. Its `RetainedOriginView` contains
only binding and policy, never a claim guard. Started/unknown admissions and live
leases do not prevent a viewer from observing that existing session. Read failure
does not use a cached target, exact-original fallback, or republish live state.

`transcript_target` and trusted producer delivery use that warm verdict only when
the existing live entry is explicitly retained. They recheck the live principal,
route, frozen policy, adapter and both routing/conversation store identities.
A producer may queue behind live work; this is not permission to claim it.
Cold restoration and every FIFO head still use the original cold verdict and
the common CP claim's graph/runtime/head/lease fences. Unknown work stays unknown
and is never replayed. Warm reads never replace the next claim's guard.

Physical origin selection beside rollback remains a separate assembly obligation.

## Explicit sealed-source baseline for live display routing

The cold and warm APIs accept an optional `source=` read-only `LocalCoordination`
handle. This dependency must be selected before reading, never after a refusal.
Without it, the original source-independent exact-closure-digest contract remains
unchanged. No source handle is discovered or opened implicitly.

With it, the original sealed source is recaptured under its existing SQL fences
and authenticated against the physical marker's complete digest, owner, session
and original source epoch. The source epoch is not the current physical epoch.
Current receipts (including absence) and singleton target must remain byte-exact.
Current routing must keep the same scope, key, session, embedded origin and all
reset/resume/security/configuration fields. Only updated-at, display-name and
nonnegative typed usage counters may evolve through normal serialization.
Duplicate fields, sanitized-away fields and unknown additions refuse. Source
failure never falls back to the current physical closure or cached evidence.

A fresh physical observation still supplies each cold claim guard; authenticated
historical policy is not execution eligibility. This additive API is not wired
into gateway selected-session assembly yet and does not activate live custody.

    scripts/run_tests.sh tests/persistence/aurora/test_origin_baseline.py

    scripts/run_tests.sh tests/persistence/aurora/test_origin_warm_view.py \
      tests/persistence/aurora/test_origin_restore.py \
      tests/persistence/aurora/test_origin_gateway_restore.py

## Explicit SessionStore routing partition

Required invariant: a selected route's conversation reads and routing writes use
one physical store and its actual epoch; unrelated routes remain rollback-owned.
The original sealed local routing rows must never receive DELETE, INSERT or UPDATE.
A missing physical route must not be reconstructed from a source shadow or mirror.

`SessionStore(..., selected_routing=SelectedRouting(...))` supplies that partition
before the first load. The immutable selection names literal session/key/source-
epoch triples, a caller-owned complete physical handle/current physical epoch,
and an explicitly read-only source handle plus original owner. The routing scope
must exactly match the SessionStore directory. Source/physical handle lifetimes
belong to the assembler, not SessionStore's default-handle cache.

Selected load validates retained warm identity against the sealed source, then
reads current physical display routing. Full saves publish only selected keys to
the epoch-fenced selected CP writer; the rollback payload receives the exact
source bytes instead. Fast selected saves use the same bounded CP verb, never an
ordinary upsert. Aliases, immutable route changes and malformed counters refuse.
The route-specific routing-owner resolver preserves `serves_same_store` assembly
checks without pretending the default rollback index is physical.

The two stores are not one distributed transaction. A mixed save can have partial
committed progress. Any refusal/unknown outcome propagates without replay, mirror
publication or persisted-generation success. An explicit later restart reads the
physical result; it does not repeat the unknown write. Ordinary nonselected-only
installations retain their previous transient mirror fallback behavior.

This is an explicit constructor integration, not automatic selected activation.
The normal authority initializer still must assemble the verified selected set,
bind every session/admission operation to its store/epoch, pass the sealed source
into retained preparation, and use observational physical startup plus selected
recovery. It must not replace the default authority or allocate a physical epoch.
The live origin canary and receipt import remain separate from this constructor.

    scripts/run_tests.sh tests/gateway/test_selected_routing_partition.py

## Installed explicit selection (default off)

`gateway.selected_routing` is an explicit list of already sealed and published
origins, empty by default. The production SessionStore initializer supplies the
selection before any load. For example (literal identifiers, not discovery):

```yaml
gateway:
  selected_routing:
    - session_id: existing-session-id
      session_key: agent:main:local:dm:existing-session-id
      source_epoch: 7
```

The assembler derives owner/home from the launch profile, reads the existing
physical epoch without allocating it, opens the source read-only, and verifies
both sealed provenance and existing physical routes. Invalid/unpublished selection
fails startup rather than downgrading. Nonempty selection with multiplexing
refuses until per-home selection is supported. Resources live until quiesced
storage shutdown; partial acquisition is closed on failure. Removing the setting
is not permission to remove source fences or reverse a transfer.

The CP observation excludes only canonical independent card working sessions
from continuation children, using the shared lineage policy. Unknown, compression,
reset and other child edges remain refusal facts; no child is deleted or reparented.
This capability release does not freeze/import live sources, configure selection,
or replay an unknown execution. The parent reconciliation card owns activation.
