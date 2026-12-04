# Scoped cron Aurora migration

`config.py` resolves process environment, home `.env`, home `aurora-cp.env`, then
root `aurora-cp.env` for a direct named profile under the default Hermes root.
Token aliases are resolved within each source before lower-priority sources.
Root `.env` is never inherited. The scope remains hostname + canonical profile home.
`HERMES_AURORA_PRIMARY=0` explicitly disables primary selection. A configured primary
without a valid per-home activation receipt now refuses storage; it never opens SQLite.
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
6. Start the 24-hour no-write observation after read handles close. Verify DB/WAL
   fences and zero profile cron SQLite open FDs again, then rename files with a
   `.quarantined-<date>` suffix. Keep activation receipts permanently and retain
   quarantined data 14 days. Do not infer a 24-hour pass from deployment alone.

Use closed loopback CP URLs for all tests. Never print CP credentials in evidence.
