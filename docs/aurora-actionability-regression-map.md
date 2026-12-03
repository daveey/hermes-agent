# Aurora actionability regression custody

This is a current-client coverage correction, not closure of the historical
stranded-card incidents. In particular, `t_01a200492da0bb4a` remains historical
FAIL / partial regressions under Option B. No incident is reopened or retried.
No command below targets live cards. Do not run server tests against the hub DB.

## Revision and scope

The source audit used historical `cf0d3bfbf586a5578e61aad087b59a80b536a3c1`,
cutover `fd58fb1bf2bb122ff5660200aeb3a232b3593fe9` (PR5059, integration
`8f4d6f298f6f54831f5933ccef280a8c9ab77d27`), read-only restoration
`e9c6dbae6c1ee8f4071a3190041aaf2067055627`, and QA
`3d6ef8a502422cb4f40d5ef9e3212ed1b03a8f5c`. This correction was authored
against core `07e505200041539ad0fab3a7f9056f6cb557f398`.

The still-shipped `hermes_cli/aurora_actionability_stamp.py` owns client stamp
policy and fencing; `kanban_aurora_tools.py` and `aurora_kanban_dispatch.py` own
its callers. This change adds behavioral tests; it does not restore old tests
verbatim, retired tools, SQLite recovery modules, or server policy. The separate
deadline-release source fix belongs only to `t_bf44b2eea48e42ec`.

The tested interface is the Aurora CLI dispatcher and tool dispatcher, with real
client methods and an injected disposable transport/store. A delayed transition
response is an immutable snapshot while the transport's card has already moved
to a second park. The tests assert the PATCH still carries the first transition's
version, loses the CAS, preserves the newer deadline and issues no retry. A fresh
control proves stamping still succeeds. ControlPlaneClient's adapter/conflict
normalization is exercised separately. The fake CAS is not proof of PostgreSQL
transaction behavior or production HTTP transport behavior.

## Supported core command

Run in `softmax-universe/daveey-hermes`, at the reviewed correction revision:

```bash
bash scripts/run_tests.sh -j 2 \
  tests/hermes_cli/test_aurora_actionability_stamp.py \
  tests/hermes_cli/test_stranded_entry.py \
  tests/hermes_cli/test_stranded_census.py \
  tests/hermes_cli/test_stranded_projection.py \
  tests/hermes_cli/test_stranded_recorded.py \
  tests/hermes_cli/test_aurora_kanban_contract.py \
  tests/tools/test_kanban_tools_aurora.py \
  tests/agent/test_kanban_stop.py \
  tests/agent/test_kanban_turn_recovery.py --file-retries 0
```

For a focused stamp/census run, pass only the stamp and census files to the same
runner. Keep retries disabled for evidentiary runs. Record HEAD, tracked diff,
exit status, full runner log, test interpreter and CI URL/head alongside results.
If a linked worktree's Git common directory is inside the real Hermes home,
`test_kanban_turn_recovery.py` can correctly trip HomeGuard during bootstrap's
update-marker inspection. Use a standalone clone of the exact committed revision
outside that home; do not disable HomeGuard or patch deployed source to get green.

## Old contract → current coverage / disposition

All old filenames below were under `tests/hermes_cli/`. The six retain suites
are separate contracts, not aliases for the current routing tests.

| Old suite | Old guarantee | Current supported evidence / disposition |
| --- | --- | --- |
| `test_kanban_retain_process.py` | Registered retain returns rc0 as a valid protocol settlement | Retain tool retired. No supported retain command or equivalent process replay. `test_kanban_stop.py` and `test_kanban_turn_recovery.py` test current settlement/authorization only. |
| `test_kanban_retain_local.py` | End exact run without resetting dependency/window; reject invalid decision; restriction survives promotion | Legacy local retain retired. Current tool routing tests cover lease identity; they do not prove retain decision, window preservation or restriction persistence. Restricted-scope semantics require owner disposition before any port. |
| `test_kanban_retain_accounting.py` | Human comment preserves accounting window and post-stop usage | Retired retain/accounting coupling. Current settlement tests are adjacent, not accounting parity. No supported historical replay command. |
| `test_kanban_retain_safety.py` | Release-first recovers only canonical safety terminal | Retired retain safety-recovery contract. Aurora deliberately permits human root override; do not reintroduce a veto on human release/archive. Whether any non-human safety-terminal invariant is needed requires server-owner disposition; no equivalence claimed. |
| `test_kanban_retain_receipt.py` | Confirm only replayed canonical receipt plus independent ended-run proof; canonical safety supersession | Retired retain receipt/confirmation protocol. Current run-token and completion tests do not establish retain confirmation parity. No supported historical replay command. |
| `test_kanban_retain_rejection.py` | Sticky rejection, one recovery, dedup across identity remap/feed/drain, late reply cannot reverse confirmation | Retired retain courier/feed protocol. Current stamp race tests cover only stamp CAS, not this protocol. No supported retain replay command. |
| `test_kanban_classification_cas.py` | Metadata-only classification, exact operation, no worker initiation/lifecycle fallback; successor ask stays unconfirmed | Old classification operation retired. New stamp suite checks transition-version CAS, capability negotiation, missing-version refusal and conflict/no retry, but not classification custody/authorization. Server CAS tests below are adjacent evidence only. |
| `test_kanban_blocked_upstream_details.py` | Chain/cycle, nearest ancestor/depth cap, foreign replicas, removed-link precedence, stale status | `test_aurora_kanban_contract.py::...::test_g_dependency_blocked_and_running_producer_card_wake` covers current panel dependency/wake hydration and no false human ask. `test_stranded_census.py` covers missing/terminal parent uncertainty. Neither proves old chain/depth/replica precedence; SQLite replica contracts are retired, not restored. |
| `test_kanban_actionability_aurora.py` | Complete read-only census, metrics convergence, lane isolation, unknown summary/probe | `test_stranded_{entry,census,projection,recorded}.py` retain the read-only subset. Added census controls require whole-status-vector convergence, bounded refusal under churn, lane-filtered counts, foreign-row refusal and UNKNOWN/no probe execution. Not old lifecycle mutation parity. |
| `test_aurora_actionability_stamp.py` | Park policy, delayed block/link replies, version fence, fixed deadlines | New same-area suite tests current create/link/schedule tool + CLI paths, block/link delayed responses, capability/missing-version refusal, ControlPlaneClient adapter conflict, old episode no renewal, read binding and malformed records. It tests supported client contracts, not every historical assertion or the separate deadline-release bug. |
| `test_kanban_actionability_dependencies.py` | Archived scope-stopped parent never satisfies child; stale recompute cannot promote; explicit renewal needed; foreign mirrors | No proven equivalent. Aurora dependencies use current server terminal/hold rules, not SQLite scope-stop/foreign-mirror rules. Current read-only census does not certify admission. Server owner must explicitly accept retirement or design a supported non-human restricted-dependency invariant. Do not silently resurrect the old veto. |

The old `63+219 PASS` numbers are historical only. Even a green run of the command
above is not equivalent original-incident replay or authorization to retry refused
work. A missing equivalence is a documented gap, not an inferred passing test.

## Server ownership and deliberately unexecuted commands

Lifecycle, dependency, admission and hold invariants belong to
`softmax-universe/daveey-hermes-control-plane`, not to a SQLite board or a client
test double. At inspected server revision
`0b8830eead089cb8ed276a2f5522a2f57bb8df5a`, the following candidate commands exist.
They were inspected, NOT executed as part of this core-only correction:

```bash
# Provision a dedicated disposable PostgreSQL database first. Its contents WILL
# be truncated by tests/conftest.py. Never use a live or shared database URL.
HERMES_CP_TEST_DATABASE_URL="$DISPOSABLE_TEST_DATABASE_URL" .venv/bin/python -m pytest \
  tests/test_actionability_fence.py \
  tests/test_card_write_run_fence.py \
  tests/test_completion_attestation_invariant.py \
  tests/test_cards_and_lanes.py \
  tests/test_reaper_promotion_and_wakes.py \
  tests/test_producer_wake.py
```

The server cases include stale-version no-write, concurrent CAS one-winner,
dependency-change invalidation, stale run-fence refusal, completion attestation,
producer wake replay/hold/dependency refusal, and
`test_human_root_override_releases_or_archives_any_card_unconditionally`.
They are a candidate current-contract command, not a claim that old retain,
scope-stop or safety guarantees survived. No server source or live lifecycle state
was changed here.

## Remaining decisions and review boundary

Preserve the deliberate human-root-override policy. Retain/courier/SQLite-replica
mechanisms stay retired in this correction. Server ownership must disposition
non-human restricted-dependency/safety semantics separately: accept their retirement
explicitly, or specify a new current-server invariant with disposable PostgreSQL
coverage. A review of these tests cannot silently select the latter or assert
parity. Review/landing evidence must carry this outstanding non-equivalence, the
exact correction head, CI result and any owner disposition; do not mark product QA
closed merely because this test correction lands.
