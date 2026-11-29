# Canonical review relation replicas (inert expansion)

This fork slice consumes Board lifetime-review evidence without enabling admission,
review reuse, verdict authority or new dispatcher behavior. It is a prerequisite,
not completion of the lifetime-review pilot.

## Transport and custody

`kanban_review_relation_sync.py` installs the three canonical relations through the
ordinary sync schema owner. Unsynced new boards get no review schema. Portable
UID joins deliberately do not create local tasks or runs, or require page order.
Native `apply_remote_changes` applies rows and its cursor in one transaction;
malformed/conflicting pages retain the original cursor. Bindings are immutable,
terminal attempt tuples seal once, and SQL REPLACE alternate-key collisions are
refused. Relation evidence is retained independently of local task-copy eviction.
Generic writes are refused; setting SQLite's applying bit is not authentication.
These tables never join the gateway capture/upload/import/reconcile inventories.

`kanban_review_relation_snapshot.py` discovers the exact ordered
`review_relations_v1` list on ordinary snapshot pages (Board PR265). Missing
advertisement means legacy transport only, UNKNOWN review coverage, not empty or
approved review inventory. A mid-pass inventory change refuses completion.
Relations use UID pagination; task_events keeps its opaque ord cursor. Snapshot
success advances to the first page's head, then native feed replay catches writes
made while paging. Version checks tolerate ordinary stale echoes without rewriting
bindings, while equal-version conflicts and contradictory sealed outcomes refuse.

Malformed review errors are typed per-board refusals with the existing bounded
backoff. Healthy sibling boards keep syncing; no invalid row is silently dropped
and no failed page is acknowledged. Mirrored JSON/owner/session fields are source
evidence, not independently authenticated identity or approval.

## Activation interlocks and known limits

There is no production relation writer, review tool, registration, claim binding,
request-aware context/landing/dependency consumer, or completeness certificate in
this slice. Keep the canonical tables empty outside isolated tests until the whole
compatible integration is reviewed and installed.

**Destructive automatic shadow rebuild currently refuses if any canonical review
row is retained.** It does so before quarantine checkpoint publication, unfreeze
start or file unlink. This preserves obligations but does not recover sync: a
compatible evidence-preserving replacement/rebuild must be completed before pilot
population/activation. No caller may bypass this refusal by deleting the mirror.
New-reader discovery alone cannot prove a pre-existing populated Board was fully
backfilled; registration needs an explicit verified inventory boundary. Native
archive/restore and corruption salvage retain bytes where possible, not fresh
canonical completeness or permission for a newly named board.

Predecessor/supersedes authorization, complete request content/digest validation,
authenticated maker/home mutation, exact reviewer/run/lease binding, request queue
fairness and all verdict/release/landing consumers belong to the remaining reviewed
integration. No inferred cross-repo identity, approval carry, budget/failure/replan
reset, or safety-release exemption is introduced here.

## Verification

Run `scripts/run_tests.sh` with:

- `tests/hermes_cli/test_kanban_review_relation_sync.py`
- `test_kanban_sync_client.py`, `test_kanban_sync_live_resync_sweep.py`,
  `test_kanban_stop_sync.py`, `test_kanban_sync_refusal.py` in that same directory
- `test_kanban_schema_owner.py`, `test_kanban_sync_schema_guard.py`,
  `test_kanban_sync_apply_schema_cache.py`, `test_kanban_sync_apply_schema_reads.py`

These exercise real native SQLite migration/apply/pull/resync and rebuild refusal,
with fake transport pages. Board workerd fixtures separately exercise real
snapshot/feed rows. Neither alone is authenticated Board-to-Core execution proof;
that composed request/claim/completion proof remains required before activation.
