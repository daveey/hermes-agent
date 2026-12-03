# Worker persistent-work telemetry after the Aurora cutover

`hermes_cli.machine_persistent_jobs.collect()` is the optional, stdlib-only
collector used by the external worker daemon's presence metrics. The daemon
publishes its valid pair in `GET /v1/workers` under `metadata.metrics`:

- `persistent_jobs`: positive observed process count, a lower bound, not cards.
- `persistent_jobs_at_ms`: wall-clock milliseconds sampled before scanning.

Both fields are omitted together on an empty/unavailable scan or a sample older
than two seconds. Missing means UNKNOWN, never zero. Positive lower bounds may
survive unrelated unreadable process entries. This is advisory occupancy, not an
admission capacity calculation.

## Inventory

The read-only Linux `/proc` scan counts every same-UID userspace process other
than the observer and every process inside a worker slot/card cgroup, including
nested descendants and other UIDs in those scopes. It classifies workspace
paths (including deleted cwd paths), slot descendants, zombies, SSH
ControlMasters, unclassified and unscoped work. Unreadable classification does
not erase an otherwise observed process. Kernel threads are recognized by the
kernel flag, never an empty argv. PID birth identity is checked again before
accepting an observation. No process is signalled or registry/service modified.

Resident same-user infrastructure is conservatively included. A lone SSH
ControlMaster left inside a slot is still occupancy, not silently ignored because
its card finished. `census()` returns bounded diagnostics; `complete` only means
this scan's readable proc inventory, not an admission-fenced machine proof.
Foreign-UID work outside slot scopes, births after enumeration, files awaiting
custody, leases and queued results are not proven absent by this scan.

## Zero-proof boundary

The Aurora cutover removed the old core drain/admission fence and results-outbox
gate as well as this import. Restoring telemetry must not silently resurrect or
pretend to activate those enforcement hooks. Consequently this collector never
publishes a zero. Even an empty readable fixture cannot authorize termination.
A stale `/var/lib/hermes-worker/drain-activation.json` file is not proof that the
removed enforcement hooks exist.

A supported, reviewed zero-capable path still needs an enforced launch barrier,
complete detached/workspace/result-custody inventory and explicit infrastructure
classification. The scaler separately requires fresh exact-instance Aurora
readback with zero active runs, zero leases and Q=0. This restoration alone does
not clear a stuck DRAIN or authorize revocation, instance termination, label
changes, gateway restarts or admission-policy changes.

## Release verification

Land through the normal reviewed core PR route, then use the supported worker
core-update or new-image path. Do not copy the module into deployed nodes or
manually synthesize presence samples. An import probe from a worktree is source
verification only. Delivery acceptance requires the installed source identity
and a naturally emitted, fresh count/timestamp pair read back from the exact
existing worker's Aurora record. If safe update is unavailable, retain UNKNOWN
and route the new-image rollout; replacement never waives old-node zero proof.

Synthetic proc fixtures run with:

    scripts/run_tests.sh tests/hermes_cli/test_machine_persistent_jobs.py
