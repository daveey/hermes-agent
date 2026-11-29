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
