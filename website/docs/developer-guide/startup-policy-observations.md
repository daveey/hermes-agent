---
title: Retained startup policy observations
---

# Retained startup policy observations

The existing authenticated, no-store `GET /api/runtime/evidence` response includes
`startup`, a fixed projection recorded at the six process-startup fact policy
consumers. It does not reread environment variables, config files, plugin discovery,
private attestation inventory, or databases. The existing authentication and warmup
boundary still governs the endpoint.

Each of `annotation`, `board`, `links`, `tree`, `sessions_early`, and
`sessions_native` has a boolean `policy`, a separate boolean `eligible`, and a
`decision_count` (zero or one). Before its consumer runs, both booleans are null.
A disabled or unmounted plugin's missing board decision is **unknown**, never OFF.
The two sessions decisions are independent: startup can consume different values
before and after deployment loading. Tree shares the BOARD switch but records its
own consumption. Empty strings retain the existing enabled semantics; this feature
adds no flag/configuration and changes no default.

`policy` is the boolean actually consumed, not the raw environment value or a
later reconstruction. `eligible` includes the consumer's existing platform and,
for early sessions, headless gate. Neither says the runtime was created, installed,
ready, closed, or covered by an accounting ledger. The response explicitly retains
`binding_coverage`, `effective_config_coverage`, and `loaded_closure` as
`unobserved`, and `full_provenance: false`. Correlate this response with the
endpoint's enclosing process identity; source-on-disk is not loaded-code proof.

The registry never resets on a favorable retry. Duplicate decisions or invalid
primitives invalidate the whole observation. A contended writer latches event loss;
a contended snapshot returns unavailable/busy. Forked inheritors refuse without
acquiring an inherited lock. The primitive latch implementation is supported only
on CPython with the GIL; other runtimes return unavailable without changing startup
behavior. No hard real-time latency guarantee is made. A writer already underway
may return true concurrently with a lost event; only a snapshot reports health.
Observer receipt-construction and writer failures (including allocation failures)
are contained after policy consumption: the original branch still receives its
consumed decision, while a sticky `event_loss` makes the retained observation
invalid. Legacy decision writers return false on these failures. Exception objects
are neither retained nor formatted. If a retained row mutation fails, event loss is
latched while the writer still owns the registry lock, before any concurrent reader
can observe the partial mutation. Partially written rows must never be consumed
as certified evidence. Input reads, normalization, and product eligibility gates
remain outside that containment boundary and propagate their original failures.
This is not an assurance of execution under process-wide resource exhaustion or
external termination, and it adds no source/config/loaded or lifetime coverage.

Separately, annotation startup/shutdown owns and joins its executor worker across
repeated lifespan cancellation. A late creation callback cannot escape its finally
block, and successful close clears custody before cancellation propagates. Failed
close retains custody. This is not a timeout/kill mechanism: a hung worker still
holds shutdown, rather than falsely claiming quiescence. Policy observations never
certify cancellation cleanup or complete-lifetime CPU coverage.

Tests exercise real startup functions with explicit runtime doubles, ordinary
read/auth behavior, a real supported audit-hook process, and actual executor
threads under repeated cancellation. These fixtures are not a natural production
roll or a CPU acceptance measurement. Installation/activation and the separate
600-second OFF/enabled-fact CPU gates require their own evidence.

## Selected-source consumer returns

The same authenticated no-store response also retains `selection`, scoped to the
enclosing process/app boot identity. Its fixed sites record **successful returns**
from the actual core consumers, not a replay of environment or source files:

| Site / contract | Retained outcome | Does not establish |
| --- | --- | --- |
| `launch_command` / `runtime_command_constructed:v1` | Command constructed | Child execution or its selected runtime |
| `config_backend` / `config_backend_selection_return:v1` | File vs other backend selected after the single existing input read | Backend name, contents, profile, effective config, successful config read |
| `plugin_api` / `plugin_api_helper_return:v1` | Host-forward helper returned, import returned, routes staged, or route helper returned | Plugin identity/content, complete imports, eventual FastAPI publication/lifespan success |

No names, arguments, config values, paths, source files or exception text are
retained. Missing/failed calls are explicitly unobserved. Outcomes accumulate in
fixed bounded counters; zero is not OFF or evidence of absence. Counts are not
paired transactions or an exhaustive inventory. In particular a successful import
may be followed by failed route registration; only the import count advances.

Each row includes its fixed contract ID and a cached fingerprint of the actual
calling core frame's code object (`caller_code_sha256`, SHA256 of CPython marshal
v2, with `code_runtime`). The frame must match the currently registered core
consumer, without importing or inspecting disk. Reference-count-sensitive newer
marshal formats are deliberately not used. The fingerprint includes `co_filename`
and `co_firstlineno`: it is path- and line-dependent, so unchanged source at different
install roots can produce different digests. This is executable-object identity,
**not** a source-file content digest, independently authenticated producer,
attestation of unmodified core code, or complete loaded-code closure. Correlating
it with retained attestation metadata does not close those gaps. Producer
integrity remains unverified, and all source-bytes/effective-config/loaded/
publication/OS-lifetime coverage fields remain unobserved.

Telemetry runs after the original effect; exceptions in input acquisition and the
original effect retain their existing behavior. Observation failures are contained
without formatting exceptions, and loss is latched before releasing the writer
lock. Busy writers, overflowing counters, changed consumer code or digest failures
invalidate the retained section; favorable retries never reset it. Busy snapshots
are unavailable, forked inheritors refuse before acquiring a lock, and non-GIL
runtimes are unsupported. These observations are diagnostic only and must never
be used as a production admission or CPU certification by themselves. They add
no configuration, collector activation, lifecycle changes or runtime measurement.
