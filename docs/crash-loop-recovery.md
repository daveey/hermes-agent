# Non-signalling crash-loop updater recovery

`scripts/recover_crash_loop.py` is an explicit, Linux-only maintenance entry for
an owned default gateway which repeatedly fails before it can serve its control
socket. It calls the installed hermes-sync `apply_core_update` on the standard
`<home>/hermes-agent` checkout. It never resets Git directly, changes PRIMARY,
opens/replaces a database, changes runtime pins, or treats unknown work as idle.

Ordinary idle updates and must-deploy retain their current fail-closed census.
The native post-cutover updater has no legacy v1 admission/checkpoint API. This
entry must not claim to restore that retired API: its gateway exclusion comes
from the real `gateway.lock` flocks acquired before GatewayRunner construction.
Legacy admission holds are also published through the installed sync helper;
other Desktop/cron/worker/governor and permission gates remain in force.

## Transaction

1. Refuse an explicit sync pause, disabled automatic updates, non-native core,
   or another drainer. Acquire every inventoried home's gateway runtime flock,
   all-or-nothing. A live runtime refuses this operation regardless of its old
   publication or active-work counter. Preserve lock records and publications.
2. Verify the exact default user-unit fragment and standard launcher argv,
   Restart=always, an active/activating state and at least three restarts. Pinned,
   wrapped and unrecognized commands refuse. Write a durable restoration receipt
   before changing supervisor policy.
3. Install a uniquely owned runtime drop-in: Restart=no and a permanently false
   start condition. Reload the manager and wait at most 5..120 seconds for natural
   process exit. No `stop`, `kill`, `restart` or gateway signal is issued. Require
   zero MainPID/ControlPID, no job, inactive/failed state and an empty cgroup.
   Starts attempted during exclusion are condition-skipped by systemd.
4. Only while holding those locks and the supervisor fence, expose the homes to
   the sync runner's existing transaction-local fenced-home census. It exempts
   only positive dead published PIDs with no live replacement; malformed/unknown
   publications and unrelated live work remain refused. Invoke standard apply;
   it retains apply.lock, its native pause and all ordinary build/permission gates.
5. Restore the exact supervisor policy, withdraw transaction-local census scope
   and admission holds, and release runtime locks before starting the original
   unit. Remove the restoration receipt only after successful supervisor start.
   Verify checkout ancestry, installed files and runtime activation separately.

The natural-exit budget is not a timeout which kills an already-launched apply.
Like ordinary sync, an accepted apply owns its own completion/recovery lifetime.

## Bootstrap and operation

Land and independently review this script on main before operating it. On an
older target, extract its exact Git blob from fetched main into a task-owned
maintenance directory, verify its hash against that blob, and run it with the
existing system Python outside the gateway. This installs no unreviewed updater
and does not move core HEAD; the reviewed script invokes the installed sync path.

Run with the verified target HERMES_HOME, not a worker's isolated home:

    HERMES_HOME=/absolute/target/home python3 /task/path/recover_crash_loop.py --within-seconds 60

An existing drainer owns drain.lock. Let it exit through a supported bounded
`hermes-sync-pause` before attempting recovery. Clear only your own pause after
its holds have unwound; never run a competing updater or delete another hold.
Natural flock contention refuses immediately; retry only after re-observation.

## Interrupted helper

`<home>/cache/core-update/crash-recovery.json` is a durable restoration obligation,
not authority to waive census. An abrupt helper death leaves it and possibly the
runtime drop-in. A later invocation refuses to steal either. Inspect the receipt,
prove its PID and update descendants are gone, and establish the native update
transaction is complete and the checkout whole before any restoration. Preserve
all native pause/update receipts if settlement is unknown. Restore only the exact
owned drop-in bytes, reload the user manager, and start the original unit after
runtime ownership is free. Never remove a foreign replacement. Retain this receipt
until the original supervisor policy and successful start are read back. This
entry deliberately provides no force/steal/resume-unknown switch.

## Evidence scope

Unit tests cover genuine cross-process flock exclusion/release, live ownership,
lock replacement, foreign/pinned commands, malformed supervisor state, timeout
without signals, cleanup, refusal and permission gates. Native disposable user-unit
proof separately exercises crash-loop -> natural exit -> concurrent start skipped
-> original Restart policy restored. Neither proof alone establishes production
activation or the source-store initializer/recovery owned by an incident consumer.
