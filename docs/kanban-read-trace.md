# Counts read BEGIN-origin diagnostic

The temporary process diagnostic `HERMES_KANBAN_READ_TRACE=1` records an ongoing
`kanban_session_activity._read_board` BEGIN span after ten seconds. It is **off by
default**. This is not a user setting, retention policy, checkpoint scheduler,
profiler, or remedy for a pinned WAL. Leave it unset in ordinary operation.

An operationally authorized, independently coordinated diagnostic startup may set
that variable for its process. Do not edit `.env`, alter a running process, force
restart, or enable instrumentation across another owner's diagnostic window just
to obtain this evidence. Removing the variable for the next ordinary startup
reverts to the original BEGIN/finally-COMMIT path with no stack capture or waiter.
Source deployment alone does not mean the diagnostic is enabled or observed live.

Logger `hermes_cli.kanban_read_trace` emits one `BEGIN read held` warning per
observed long span with elapsed seconds, PID, originating native TID/thread name,
connection identity, source label and up to 16 detached BEGIN-origin frames
(basename, line number and function only). No SQL, parameters, database pathname,
source text, local variables or frame/connection references reach the waiter.
The explicit BEGIN starts the clock; SQLite can acquire its actual read mark on
a later SELECT. Thus elapsed BEGIN time is an upper bound on snapshot age, not
an exact connection-to-SHM-mark attribution.

`registered_at_sample=true` means the span's detached record remained in the
registry when sampled, **not** that SQLite was verified in a transaction then.
COMMIT runs before disarm, so sampling can occur after successful COMMIT but
before record removal; emission can be later still. Neither operation is locked
against the monitor, deliberately avoiding a diagnostic lock that might stall
the reader. The caller's original COMMIT runs on both
success and body failure; a COMMIT error retains its original precedence and
still cancels the diagnostic. The outer caller still closes the handle. No
SQLite method is called by a diagnostic thread.

One daemon monitor exists per enabled process. It sleeps on a condition until a
registered read's ten-second deadline or a registry change; it never polls SQL.
At most 64 detached records are pending. Saturation skips tracing (never the
read). Cumulative dropped/setup-failure counts are emitted by the monitor, not
the reader; if monitor startup fails they await the next successful startup.
User logging handlers run outside the registry lock, so even a blocked handler
cannot block registration, COMMIT or cancellation. Handler failure is contained.
A long read can outlive its one report. The monitor remains asleep after the
registry becomes empty; it is a single bounded opt-in thread, not one per read.
An interrupted thread start is not retried in that process, because Python may
already have started the daemon; cancellation still preserves caller COMMIT.

## Evidence limits

This first consumer covers **only the counts `_read_board` transaction**. It does
not instrument `_read_remote_links`, `_read_session_tasks`, notification readers,
implicit SELECT cursors or state.db. Silence cannot prove absence of a pin:
coverage, saturation, logger health and Python scheduling must be considered.
Pair any live warning with separately authorized WAL/SHM/lock/PID-birth evidence.
Do not call a warning alone a unique WAL-holder identification or a producer fix.

## Disposable verification

Use `scripts/run_tests.sh tests/hermes_cli/test_kanban_read_trace.py
 tests/hermes_cli/test_kanban_read_trace_controls.py
 tests/hermes_cli/test_kanban_parked_snapshot.py` (one command, paths separated by
spaces). The integration fixture proves an independent writer's PASSIVE
checkpoint cannot finish while the counts snapshot is held, receives the warning
before releasing that snapshot, then proves checkpoint completion after close.
The checkpoint belongs only to that disposable fixture, never production.
Controls cover unset behavior, detached/sanitized origin, cancellation, capacity,
worker/setup/logger failure and original BEGIN/body/COMMIT exception semantics.
