# Typed legacy runtime notes

## Required invariant

An adopted typed Aurora projection is never a source-original record. Runtime
observations remain labelled `typed_legacy`, with `exact_originals_available`
false and explicit non-original provenance. NULL originals, source ordering,
readiness, physical-owner selection and rollback state are not reconstructed or
changed. Unknown writes are not replayed.

## Runtime note integration

`AuroraSessions.runtime_observation` reads the plain relational
`GET /v1/sessions/{id}` route. It scopes resolution by profile name and requires the exact session ID,
matching returned profile and valid lifecycle timestamps, then labels the result as a
non-original projection. No adoption marker or original-cells message endpoint
is required. Missing, malformed and refused reads never select an original-cell
fallback. `get`, SessionRecords and HydratedSessionRecords are unchanged.

The gateway's closed-chat decision can consume this labelled observation.
`note_if_unviewed` passes the existing authority epoch and claimed admission's
generation and session ID to `AuroraMessages.append_claimed_completion_note`.
Only an explicit typed envelope selects CP's typed completion-note append. The
server rechecks owner, epoch, generation, status, native lease and deduplication
within its existing transaction. An admission/physical-target mismatch refuses;
it is not retargeted. CP message IDs stay inside the labelled acknowledgement,
not a fabricated source MessageId. Exact-source and nonphysical notes retain the
existing writer.

## Primary relational cold restore

Aurora-primary assembly selects RelationalBindings for local receipts. Receipt
reads, inventory and root identity checks use the owner-scoped relational row,
not the graph or a local state.db. A positive typed runtime observation supplies
stored route/chat/principal identity, never policy. The receipt supplies explicit
policy; restore_policy and the normal local identity checks still apply. Missing
policy, foreign targets and ambiguous compression/reset continuations refuse.

The ordinary FIFO claim carries the exact raw receipt used during preflight.
CP compares it after the same session row lock used by receipt mutation and
revalidates ownership, root topology and the existing native TTL lease. Therefore
independent preflight reads are observations, not execution grants. Configuration
edits cannot race through a started/unknown execution, and stale claim witnesses
refuse even after deletion. Unknown writes are not automatically replayed.

Typed roots support completion notes, not model turns or reset/compression.
Unsupported receipt mutations explicitly refuse rather than write graph state
behind relational reads. The optional legacy Bot Chat rename sweep is not run in
this mode: typed title projections are not authority for destructive exact-source
cleanup. API bindings retain their existing separate implementation. No archived
source-freeze, selected-routing or rollback-shadow path is activated. No automatic
production import or historical execution replay is introduced.

New-row materialization retains the explicit creation receipt in its original
model_config in the same INSERT transaction. If the later receipt publication
fails, an explicit same-request creation retry can finish publication after
checking exact source bytes, principal/request identity, route and frozen request.
Ordinary receipt reads and boot inventory never synthesize that missing policy
or automatically replay an interrupted creation write.

## Verification

Run the canonical test runner on
`tests/persistence/aurora/test_typed_legacy_runtime.py`,
`tests/gateway/test_unviewed_completion_notes.py` and
`tests/persistence/aurora/test_transcript_detached_atomic.py`.
These prove explicit selection, malformed/refused observation handling, gateway
claim propagation, strict-note regression controls and no unknown-write replay.
They are not a real core-to-CP-to-PostgreSQL cold-restore proof.
