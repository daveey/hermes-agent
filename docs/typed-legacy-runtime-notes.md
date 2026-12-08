# Typed legacy runtime notes

## Required invariant

An adopted typed Aurora projection is never a source-original record. Runtime
observations remain labelled `typed_legacy`, with `exact_originals_available`
false and explicit non-original provenance. NULL originals, source ordering,
readiness, physical-owner selection and rollback state are not reconstructed or
changed. Unknown writes are not replayed.

## Runtime note integration

`AuroraSessions.runtime_observation` explicitly opts into the CP records/read
union. Typed envelopes require matching physical owner, session ID, complete
adoption marker and valid lifecycle timestamps. An exact envelope is validated
before selecting the existing strict reader. Refused reads never select a
fallback. `get`, SessionRecords and HydratedSessionRecords stay exact-only.

The gateway's closed-chat decision can consume this labelled observation.
`note_if_unviewed` passes the existing authority epoch and claimed admission's
generation and session ID to `AuroraMessages.append_claimed_completion_note`.
Only an explicit typed envelope selects CP's typed completion-note append. The
server rechecks owner, epoch, generation, status, native lease and deduplication
within its existing transaction. An admission/physical-target mismatch refuses;
it is not retargeted. CP message IDs stay inside the labelled acknowledgement,
not a fabricated source MessageId. Exact-source and nonphysical notes retain the
existing writer.

## Remaining cold-restore boundary

This note integration is not full cold restore. `_checked_entry`, binding
`validate_lineage`, `restorable` and `compression_adoptable` still require their
original cuts. A supported typed cold path needs a coherent owner-scoped retained
receipt plus target/lineage closure cut, not independent projection/receipt GETs.
Restore only retained explicit policy; absent policy, ambiguous continuation and
missing target bytes must refuse. Do not infer them from the projection. Target
reconciliation and historical backfill are independent follow-ups; this change
neither reconciles nor backfills them.

## Verification

Run the canonical test runner on
`tests/persistence/aurora/test_typed_legacy_runtime.py`,
`tests/gateway/test_unviewed_completion_notes.py` and
`tests/persistence/aurora/test_transcript_detached_atomic.py`.
These prove explicit selection, malformed/refused observation handling, gateway
claim propagation, strict-note regression controls and no unknown-write replay.
They are not a real core-to-CP-to-PostgreSQL cold-restore proof.
