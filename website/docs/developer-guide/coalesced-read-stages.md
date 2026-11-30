# Coalesced read stage evidence

The existing local `request-stages-<pid>.jsonl` journal observes allowlisted HTTP
polls. It records fixed fields, not query arguments, cache keys, SQL, callable
names, results, exception text, or board paths. Request paths are the ingress
allowlist, not arbitrary URLs. There is no additional stream, polling loop,
background worker, configuration flag, or change to journal retention.

## Correlation and clocks

Supply a unique 32-lowercase-hex `X-Hermes-Req-Id` per request. `read_join`
retains each caller's request `id` and the shared leader `read_id`. Worker and
phase rows retain that leader's identity even after caller cancellation. A
coalesced follower does not execute another worker. The actual runner installs a
worker-local read scope and resets it in `finally`.

`read_worker_start`, `read_worker_end`, `read_phase_start`, and `read_phase_end`
add `native_tid` (`threading.get_native_id()`) and cumulative `thread_cpu_ns`
(`time.thread_time_ns()`), sampled on the executing synchronous thread. Phase
rows also add the fixed `phase` below. Subtract CPU only between rows with the
same process boot, PID, read ID and native TID. TIDs can be recycled: do not join
across process lifetimes. The existing `mono_ns` delimits elapsed intervals;
`utc_ns` is only a wall-clock correlation aid. No serialization CPU delta is
computed: serialization can run on a different thread.

## Fixed phase vocabulary

| Phase | Inclusive scope |
|---|---|
| `live_rows` | Resolve the live DB path, select retained rows or rebuild/fallback; includes refresh custody and live build |
| `live_build` | Live materialization and existing row accounting |
| `live_project` | Fresh live clock/config/profile projection |
| `shadow` | Shadow discovery, selection/build/project, merge or suppressed replica-read failure |
| `shadow_build` | Selected shadow inventory, bounded materialization and ownership metadata |
| `shadow_project` | Fresh shadow projection; final merge remains inside `shadow` |
| `live_refresh_wait`, `shadow_refresh_wait` | Immediately before entering the existing refresh lock context until acquisition returns |
| `live_refresh_held`, `shadow_refresh_held` | Immediately after acquisition until after the existing lock context releases, including exceptional exits |

These spans are **inclusive and nested**, never exclusive costs to sum. There is
one start/end pair at most per phase per shared read (20 additional records
maximum), even if a future fallback invokes a phase repeatedly. Repeated phases
are not aggregated: only their first occurrence is observed. Native/nonlegacy
fact-view routes may bypass these legacy board phases; a missing phase alone
is not proof of a stall or failure.

The wait start exists while blocked, and the held start exists during the held
body. Wait-end/held-start establish acquired custody; held-end follows release.
Boundaries include the observer's own small enqueue costs and scheduler delay
between acquisition/release and sampling. Exceptions preserve end records;
caller cancellation does not cancel a shielded shared worker. Process death,
retention loss, queue drops and IO loss can still leave incomplete intervals.

## Interpretation

| Observation on an exact correlated read | Next finite action |
|---|---|
| Submit but no worker start | Inspect existing admission/runner queue stages and same-interval pool state |
| Refresh wait start but no end | Join the worker TID to out-of-process stacks and identify the actual lock owner; do not infer owner from CPU alone |
| Acquired/held interval dominates | Locate held work with nested build and same-interval nonblocking stacks; the lock need not be the initiating cause |
| Long phase, high same-thread CPU | Inspect measured executing stacks within that phase |
| Long phase, low same-thread CPU | Collect scheduler/GIL/IO/lock evidence; CPU alone cannot discriminate these |
| Worker end then late result/headers | Inspect result scheduling/serialization/transport stages separately, without cross-thread CPU subtraction |
| No correlated event or incomplete pair | Check boot, sequence, drop/IO-loss, retention, PID/listener identity, source activation and capture boundaries before drawing conclusions |

The journal's existing queue, rotating files, coverage rows and loss counters
are unchanged. It remains passive evidence, not a recovery detector. Passing
fixtures or a quiet capture cannot establish production recovery.
