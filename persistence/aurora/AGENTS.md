# Aurora Persistence Backend (`persistence/aurora/`)

## Condemned-Subsystem Delete-Only Freeze (`coordination_cp/` & `original_*_cells` Sunset)

`HERMES_AURORA_PHYSICAL_OWNER=1`, `original_*_cells`, `listing/v1|v2`, `transcript/edit/{read,replace}`, and `worker-graph/page` SQLite-in-Postgres emulation are **condemned for complete deletion** (historical bytes archived immutably in S3 at `s3://hermes-control-plane-blobs-767406518141/transcripts/archives/original-cells-sunset-20261210/`).

1. **Never re-enable `HERMES_AURORA_PHYSICAL_OWNER=1` or backfill `original_*_cells`:** All homes and workers transition permanently to `physical_owner=false` (`aurora_home_cutover_policy`), serving sessions, transcripts, usage, search, and lineage exclusively over typed relational Control Plane routes (`/v1/sessions`, `/v1/sessions/{id}/messages`, `/v1/runtime/*`, `/v1/state/*`).
2. **Delete-Only freeze on `persistence/aurora/coordination_cp/`:** Do not add net-new client modules, `/v1/coordination/*` endpoints, whole-home snapshot cuts, or SQLite-cell parity tests under `persistence/aurora/coordination_cp/`. Only caller cutover onto typed relational endpoints, P0 reverts, and module deletion PRs are permitted.
3. **Scoped multi-host runtime epochs:** Multi-host gateway epoch fencing uses `(install_id, profile_home)` on typed `/v1/runtime/epochs` and relational `/v1/state/*` tables — never couple gateway epoch ownership to `original_*_cells` session/message hydration.
