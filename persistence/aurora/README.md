# Aurora backend & physical-owner sunset (typed relational cutover)

The public AuroraBackend binds repositories to the requested canonical home and
its existing root install_id. It never creates identity, local coordination or
state SQLite, including memory, and never falls back after CP refusal or unknown
outcomes. Same-name profiles in distinct physical homes remain distinct owners;
canonical session IDs and existing gateway epoch allocation are unchanged.
No constructor or reader provisions readiness or allocates a gateway epoch.


Required invariant for a primary home: `HERMES_AURORA_PRIMARY` selects Aurora
for sessions, messages, bindings, coordination and runtime admissions over typed
relational Control Plane endpoints (`/v1/sessions`, `/v1/sessions/{id}/messages`,
`/v1/runtime/*`, `/v1/state/*`). Physical-owner SQLite-cell emulation
(`HERMES_AURORA_PHYSICAL_OWNER=1`, `original_*_cells`, `listing/v1|v2`,
`transcript/edit/{read,replace}`, and `worker-graph/page`) is **condemned for
complete deletion** (historical `original_*_cells` bytes archived immutably to
`s3://hermes-control-plane-blobs-767406518141/transcripts/archives/original-cells-sunset-20261210/`).
Never backfill `original_compression_cells`, never re-enable `HERMES_AURORA_PHYSICAL_OWNER=1`,
and see `persistence/aurora/AGENTS.md` for the delete-only freeze rules.

Required invariant: ordinary physical-owner assembly defaults OFF. With no explicit
rollout override, Hermes reads `GET /v1/hosts/{host}/home-cutover-policy` with the
canonical absolute `profile_home` query. Host names are the OS hostname, exact and
case-sensitive (not gateway aliases). Different profiles and `.hermes` versus
`.bb-hermes` remain distinct keys. Only a configured, strictly boolean ON policy
with a positive integer revision and matching host/home enables cutover. Missing
policy/route, malformed replies and CP errors stay OFF; bootstrap readiness and
`HERMES_AURORA_PRIMARY` alone do not enable it.

Selection is pinned per backend/home for its lifetime, so coordination-owner and
store assembly cannot disagree if CP changes between calls. Restart/recreate the
backend to apply policy edits. Existing explicit `HERMES_AURORA_PHYSICAL_OWNER`
process overrides (then profile/root `aurora-cp.env`) are retained for staged
rollout and emergency rollback: only `1/true/yes/on` enables; other nonempty values
stay OFF. OFF selects the remote label adapter, never local SQLite. Explicit
`open_physical` remains caller-selected and independent of ordinary selection.


The canonical exact-key receipt reader is
`/v1/coordination/runtime/bindings/receipt/read`; a missing or refused canonical
receipt does not authorize a SQLite fallback or policy reconstruction from a
session row. This selector alone does not reconcile pre-existing local receipts,
qualify typed-legacy delivery, or authorize deployment. Those remain end-to-end
acceptance requirements, not evidence supplied by the backend selection tests.

Existing CP repository reducers are assembled by coordination_cp/assembly.py.
Graph writes preserve the allocated epoch instead of promoting authority from
caller arguments. Metadata, coordination, routing, bindings, workers and hosted
repositories share the bound owner. PhysicalTransport rejects unqualified label
routes before HTTP. The landed coordination_owner helper is retained.

Current session creation uses the physical CREATE/KEEP PUT contract from CP330
(ff71a26c1edbacbccae1d794e1c62d98ccfccfe4). Source and projection materialize in
one server transaction, while graph reserve followed by ensure remains TWO
transactions, not atomic graph+session publication. Existing source rows remain
unchanged. Rich session reads retain original prompt joins and canonical IDs.

Usage deltas and dedicated auxiliary reports use the current physical epoch,
original six-key ledger and session state-version CAS. A refused/unknown delta is
never retried using a refreshed version. queue_usage retains the best-effort turn
boundary. Submissions from every handle of one backend/home share ticket order,
including dedicated auxiliary reports; flush_usage has a bounded barrier for all
previously accepted work and stays false after any unacknowledged write. Missing
ordinary rows use one owned CREATE/KEEP followed by a fresh source cut and CAS;
auxiliary observations never create rows. Deletion/CAS failure or uncertain PUT
never authorizes resurrection or delta replay. Totals use
both owner dimensions. recent_route and auxiliary reads use real ledger rows,
not inferred session attribution. Global counters, set_billing_route, analytics
and other unported label routes explicitly refuse; these are remaining runtime
surface gates, not successful parity claims.

Public original_model_usage and original_messages expose detached bounded source
observations for daemon consumers. Model usage uses CP330's owner-only source
cut with no epoch field. Whole-home messages require the bounded owner-wide
`runtime/transcript/catalog/read` cut with the existing owner plus current epoch,
never a synthetic session ID or an empty hydrated-catalogue shortcut. Message
readiness and original sequence must be proven even for an empty home.

The transcript catalog route and usage source-placeholder promotion are currently
blocked on server prerequisite t_e3b259b6f3ed4082. This draft client must not be
activated against CP330 alone. The new request shape is specified on that card;
its implementation, review and landing are not implied by client fake-wire tests.
Observers never allocate epochs, adopt source or create readiness.

Qualification includes public SQLite vetoes, exact-home identity and epoch tests,
actual core create/get/append/usage plus CPBindings reserve/get and populated
boot reads over authenticated TCP CP330/disposable PostgreSQL, and daemon usage,
transcript and settlement readers. SQLite is used only by isolated test oracles.

NOT activation-ready: full regressions, numeric/source parity boundaries,
mutation coverage, exact-head required CI, separate-execution review and guarded
landing remain mandatory. This change does not edit persistence_assembly.py,
change any configuration/PRIMARY, deploy, import historical source, stop services
or delete retained evidence. Source cleanup retention remains a required gate.