# Scoped cron Aurora migration

`config.py` resolves process environment, home `.env`, home `aurora-cp.env`, then
root `aurora-cp.env` for a direct named profile under the default Hermes root.
Token aliases are resolved within each source before lower-priority sources.
Root `.env` is never inherited. The scope remains hostname + canonical profile home.
`HERMES_AURORA_CRON` selects ONLY cron: process > owning home `.env` > owning
home `aurora-cp.env` > root CP file for existing direct named profiles. `CRON=1`
works even with global `PRIMARY=0`; `CRON=0` disables cron selection even when
`PRIMARY=1`. With no CRON declaration, legacy PRIMARY semantics remain unchanged.
Invalid declarations refuse storage. No session/Kanban selectors are modified.
Runtime cron storage is Aurora-only. An unset/disabled selector, a non-owning store
path, or a configured primary without a valid per-home activation receipt refuses
storage; none can open or create a local database. Retained SQLite schemas and local
connections live only in `tests/fixtures/cron_sqlite.py`, installed explicitly by
unit-test fixtures. Offline migration and handoff tools below remain separate from
runtime construction.
Plan activation promptly after deployment for every configured home, including empty
profiles, or they will correctly refuse cron work until imported and activated.

`python -m cron.storage.migrate_cron --home <profile-home>` is the durable version
of the B1 operator importer. Default mode rolls back. `--apply --source-quiesced`
requires the operator to establish a quiet source data fence; the flag does not stop
services. Missing notepad/delivery files or optional tables are recorded as absent,
counted as zero, and never created. Missing executions.db is an error. Import all
five destination tables, with exact keys/counts/values parity and a fresh transaction
readback before activation. Existing conflicting destination data fails closed.

Online procedure (no service stop or Desktop reconnect fence):

1. Inventory all profile cron stores and separately record already-activated homes.
   Do not redo an existing root cutover. Use the deployed runtime and hostname.
2. Observe DB/WAL mtime_ns + size through a quiet window; run rollback dry-run,
   then apply with INSERT ON CONFLICT DO NOTHING. A changing data fence refuses;
   wait for a bounded quiet opportunity rather than disabling writers.
3. Recheck the returned data fence, atomically publish `cron-aurora-primary.json`
   containing `version: 1`, the verified `scope`, activation time and evidence path.
4. Run `--apply --source-quiesced --catch-up` after activation. This mode requires
   a valid receipt and preserves Aurora's newer existing keys/values. It imports
   only missing keys, reports retained conflicts, and verifies the resulting union
   in a fresh transaction. Delivery keys tombstoned at either source or destination
   are not restored; `tombstoned_deliveries` counts those skipped source rows.
   Terminal receipts also supersede previously imported destination payloads:
   catch-up removes those obsolete delivery rows in the same CP writer transaction
   as the tombstone import, reporting `reconciled_deliveries`. This exception to
   retained destination values prevents replay of a pending copy after an old
   source writer terminalizes/prunes it. Rollback restores the entire prior state.
   Unpruned source terminal rows are compacted into equivalent terminal receipts
   as well; waiting for source retention must not leave an old pending copy live.
   Already-terminal destination payloads remain authoritative and unchanged;
   stale source receipts cannot replace their outcomes or metadata.
   Do not use its union counts as preactivation parity.
5. Verify each live store selects the Aurora adapter. Record all per-table counts,
   absent sources, source fences, lsof open-file inventory and activation receipts.
6. Campaign ruling (2026-12-04) waives multi-hour/24-hour soak and quiet-baseline
   timers, not custody or parity. After activation, mandatory catch-up and point-in-time
   zero-live-holder proof, immediately quarantine with `.quarantined-<date>` suffix;
   retain data 14 days and keep activation/fence receipts permanently.

## Enforced root online handoff

Deploy this source through normal core delivery before touching root stores. Verify
installed AND loaded constructors for all cron callers, including gateway schedulers,
external workers and fallback daemons. An old pre-selector runtime can still lazily
create an absent optional SQLite file: absence of FDs is not proof it cannot do so.
Do not prepare or quarantine under such a runtime; let normal delivery/natural retirement replace
it. Triggers fence retained handles to existing tables, including cached statements
and WAL readers attempting read-to-write upgrades. They are not a sandbox against
arbitrary SQLite DDL or an operator removing fences.

Use the installed managed runtime's Python, the real canonical hostname, and the
physical owning home (resolve Mac symlinks). Never set global PRIMARY for cron:

```sh
HERMES_AURORA_CRON=1 <installed-python> -m cron.storage.handoff --home <root-home> prepare
HERMES_AURORA_CRON=1 <installed-python> -m cron.storage.handoff --home <root-home> activate
```

`prepare` commits a durable execution-admission trigger, allowing already admitted
work and delivery sends to complete naturally. `phase: draining` is not activation:
rerun after natural terminal completion; never mark live work terminal or signal it.
It acquires write locks across every existing source, rechecks terminal execution
AND delivery states, installs INSERT/UPDATE/DELETE fences on all existing tables,
and publishes `cron-source-fenced.json`. Missing optional originals remain absent;
updated constructors refuse to recreate them after this fence even with CRON=0.
Owning-home constructors hold cross-process shared leases through local opening and
schema initialization. Preparation takes the exclusive lease without waiting:
an already-selected constructor causes `draining`, not an unfenced late original.
Delivery drain/recovery holds the shared lease through post-send execution AND job
write-back; terminal send status alone is not settlement. Queued execution/job
outcomes also keep preparation draining after failed write-back. Repair those via
idempotent outcome settlement before freeze, never by sending again.
Failed or interrupted preparation stays closed; rerun preparation to finish fences.

`activate` serializes operators with an online lock; it verifies exact fence SQL,
uses the existing B9 importer for committed full-key/count/value parity and data_fence,
atomically fsyncs a `catching-up` receipt (live constructors refuse it), runs mandatory
B9 catch-up preserving terminal/tombstone anti-replay, then atomically publishes
`phase: ready` with both reports. Failure leaves fences and pending receipt intact;
retry activate, do not delete the receipt or unfreeze SQLite. Pending receipts bind
all source values, schemas and optional-file/table absence. A natural WAL checkpoint
between retries may change physical placement: exact logical-manifest equivalence
is required to recover, while each observation/import still checks its own physical
data_fence. Changed values/schema/absence or missing/conflicting triggers refuse.
A failure before pending
publication is recovered by repeating strict parity/import (no conflicting overwrite).
Legacy B1/B9 version-1 receipts without phase remain valid.

After ready, persist ONLY `HERMES_AURORA_CRON=1` in the owning home's `.env` (using
its normal configuration owner, preserving all other values). A one-shot process
flag alone is NOT live activation. Fresh installed selector must show global PRIMARY
unchanged (including MBP PRIMARY=0), correct per-home scope and the CP adapter for
all three paths; CP errors must refuse, not fall back. Record full parity, source
fences and point-in-time noFD before B8c quarantines. Keep source-fenced marker so
explicit CRON=0 cannot reopen or synthesize a retired SQLite original.

Use closed loopback CP URLs for all tests. Never print CP credentials in evidence.
