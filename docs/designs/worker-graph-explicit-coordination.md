# Explicit worker-graph coordination (source-only)

`persistence.aurora._worker_graph_coordination.WorkerGraphCoordination` is an
explicit dependency-injection boundary, not a backend selector or activation.
Construct it with an already-scoped object implementing `call(method, path,
**body)` and the required `read_only` flag. It reads no configuration, creates no
scope, has no database path, and does not expose a persistent-store adapter or
transaction/read-connection contextmanager. `AuroraBackend.local()`, the served
registry, and primary selection remain unchanged.

Each `read` or `write` executes a complete repository callback against all 13
hydrated tables. Writes publish metadata, authority, the existing paired ledger,
and workers together with one four-clock CAS. The underlying transition only
recomputes on an `AuthorityRefusal('revision_conflict')` directly caused by an
actual `ControlPlaneError` with HTTP status 409, at most four attempts. Unknown or
invalid acknowledgements never trigger an automatic retry or success. This is
owned-loopback contract evidence, not a live CP deployment/cutover proof.

## Caller boundary

Pass the adapter directly to `AuroraWorkerExecutions` or `AuroraBindings`.
For graph-only coordination closures use
`AuroraCoordination.for_worker_graph(adapter)`. That seam installs neither a
Context nor a fake persistent store; ordinary construction still obtains the
real local store adapter. The method does not certify all coordination methods.
Unsupported SQL fails instead of returning a missing-domain default.

Setup callbacks can only issue existing-table `CREATE TABLE IF NOT EXISTS`
no-ops. Every known table is present before setup; the SQL authorizer refuses
unported names, schema/transaction changes, attachments and namespace reads.
Empty restricted `executemany`, even with exhausted iterators or cached SQL,
refuses without a dummy write. Callback results must be detached scalar, row,
container or dataclass values, never cursors, connections or lazy iterators.

The epoch fence is reused from `LocalCoordination.check_epoch` without creating
an instance or opening a physical file. Existing authority/ownership checks are
not relaxed. Failures never select legacy SQLite.

## Exercised real worker entry points

The public integration suite exercises `register`, `adopt`, `verify_claim`,
`execution_session`, `has_live_worker`, `claim_origin`, `publication_target`,
`reserve_child`, `persist_operation`, `finish`, `acquire_turn_lease`,
`renew_turn_lease`, `cleanup_turn_lease`, `acquire_compression_lock`,
`renew_compression_lock`, `compression_lock_holder`, `cleanup_compression_lock`,
`dispatch_delegation`, `record_delegation_child`, `complete_delegation`,
`read_delegation`, `pending_delegation_event`, `claim_delegation_delivery`,
`release_delegation_delivery`, `defer_delegation_delivery`,
`ack_delegation_delivery`, `drop_delegation_delivery`, and `withdraw_delegation`.

These calls reach the real `_apply_receipt`, strict sequence/digest replay,
retired receipts, finish compaction and descendant retirement. Tests inspect the
actual replacement envelope, sequence/status/receipt, ledger and all four clocks.
Conflict tests refresh epoch, assignment and ledger before reevaluating. A
binding-history test reserves and resets a real binding, then uses that hydrated
history inside the worker turn-acquire and cross-lineage cleanup closures. These
are not a new set of independently committed statement adapters.

Graph-only binding proof also covers `receipt`, `lineage_owner`,
`conversation_ids`, `target_has_history`, `handoff_head`, `list_lineages`,
`reset_target`, and `end_idle`. Coordination proof covers ordinary turn and
compression acquisition/renewal/release/holder reads plus
`request_handoff(require_settled=True)`, `has_pending_handoffs`,
`list_pending_handoffs`, `claim_handoff`, `complete_handoff`, and `get_handoff`.
`list_pinned_subagents` explicitly refuses on the graph-only seam because its
inherited implementation opens a physical store directly. Its default local
path is retained and tested. Other existing methods are not certified by this
scoped proof.

## Explicitly unsupported worker entry points

The existing refusing protocol verbs remain unchanged:

- append_compression_transcript, append_transcript, clear_compression_cooldown,
  clear_session_activity, compact_transcript, compression_boundary,
  compression_history, compression_lineage_view, compression_session_context,
  compression_watermark, create_session, end_session, latest_conversation_role,
  lose_reservation, message_role, next_session_title, patch_session_sidecars,
  publish_compression_child, record_auxiliary_usage, record_compression_cooldown,
  record_usage, reopen_orphaned_compression, reserve_for_admission,
  restore_compression_cooldown, session_lifecycle, set_compression_fallback_streak,
  set_compression_ineffective_count, set_compression_recovery_deadline,
  set_latest_user_api_content, set_message_api_content, set_session_billing_route,
  set_session_system_prompt, set_session_title, set_session_title_source,
  set_session_tool_pin, set_user_message_content, touch_session_activity.

Session/transcript-only `persist_operation` names also continue to refuse.
Identity, purge, topics, obligations, hygiene and hosted rooms are not graph
capabilities. Direct unported SQL and public hygiene/obligation controls refuse.
They are not silently emulated by empty tables.

## Session effects and evidence limits

Binding tests use the existing semantically graph-only `ctx=None` path.
`AuroraBindings` with a Context may GET/PUT sessions before/after its graph write;
those are separate HTTP effects, not part of a graph CAS or a replayable callback.
Do not nest such repository calls inside graph callbacks or claim cross-request
atomicity. Callbacks must be side-effect-free outside their supplied connection.

Tests use only explicit test-owned loopback servers/fake remotes. The evidence
launcher pins `HERMES_CONTROL_PLANE_URL`, `HERMES_AURORA_CP_URL`, `AURORA_CP_URL`
and `HERMES_CP_URL` to dead loopback before collection and installs socket/HTTP
nonloopback tripwires. Owned fixtures explicitly replace their needed aliases.
A memory-only SQLite tripwire and file-content/mtime/directory controls prove no
physical SQLite open/create, including failures. Original default/SQLite tests
remain separate controls. Production selection, activation, writer exclusion,
backfill parity, quiet windows and quarantine are deliberately not performed.
