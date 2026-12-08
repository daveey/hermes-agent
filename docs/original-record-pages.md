# Paged physical session records

`SessionRecords` and `HydratedSessionRecords` preserve the original small-owner
single-page wire path. On its definitive 409 `storage_unavailable` refusal they
negotiate `original-cells-page-v1` from the paired expanded control plane:
https://github.com/softmax-universe/daveey-hermes-control-plane/pull/477

Required invariant: no projected reconstruction, local SQLite fallback, partial
catalogue publication, or automatic restart on a changed cut. All pages must
retain the same content cut ID, section order, monotone keysets and (when joined)
prompt revision. Global duplicate session IDs and source row orders refuse after
collection; physical source order is restored across page boundaries. Old list
budgets still apply to legacy responses; only validated per-page traversal can
produce an owner-wide result exceeding 10,000 sessions/100,000 timestamps.

The cut identity is optimistic, not a pinned historical PostgreSQL transaction.
Every page validates all originals and readiness in its own repeatable-read cut.
Changes between pages produce `original_cut_changed` and discard all partial
results; identical restored bytes are content-identical, not evidence that no
writer ran. A later mutation still needs its existing locked revalidation.

Suggested rollout: deploy the additive CP contract first, then this consumer.
Old CP servers and unknown/network failures never trigger a retry. A definitive
404 for expansion retains the original storage refusal. The title-only legacy
exclusion path deliberately remains separate and unchanged. No readiness flags,
epochs, scopes, importers or backfill behavior are changed.

Tests: `scripts/run_tests.sh tests/persistence/aurora/test_record_pages.py
 tests/persistence/aurora/test_session_records_physical.py
 tests/persistence/aurora/test_session_hydration_physical.py`.
The new real loopback HTTP fixtures cover a 10,003-row owner, 100,007 timestamps,
global source ordering, same-cut joined prompts, malformed continuations and
atomic refusal. Real PostgreSQL keyset/MVCC proofs live in the paired CP tests.
