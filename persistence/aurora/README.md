# Aurora physical-owner assembly (qualification in progress)

`persistence_assembly` selects this backend for a home whose own persisted
`config.yaml` sets `persistence.provider: aurora`. Existing legacy cutover flags
retain their selector behavior. This source change does not change any home's
configuration, activate a runtime, provision CP domains or migrate source data.

Required invariant: distinct physical homes with the same logical profile must
not share authority, metadata or terminal accounting. Canonical session IDs and
logical profile metadata must remain unchanged. No runtime repository may open
SQLite, including memory, or fall back after a CP refusal or unknown outcome.
Terminal readers must not allocate a gateway epoch.

Suggested mechanism: `coordination_cp.assembly.PhysicalRepositories` binds the
requested canonical ProfileScope to the existing root `install_id` plus its exact
`profile_home`. It reads identity without creating, repairing or cloning it;
missing or malformed ownership refuses. The requested home's root is resolved
explicitly, not from the process launch profile. Both writable and read-only
public constructors use the SQL-free CP coordination, metadata, routing, binding,
worker, profile-identity and hosted repository classes. Backend closure closes
all owned transaction handles and the transport. It never creates a local
`state.db` or `aurora-coordination.db`.

The existing `open_persistence_reader(Path(home))` directory door is the public
observation-only accessor; an explicit database-file target still intentionally
names SQLite. Physical session row reads preserve their canonical IDs through
the original-record route without allocating an epoch. Health/ready observations
use the physical latest-epoch read, not profile-label listings. The same physical
home's gateway lock still guards actual epoch allocation. Public graph reducers
may not manufacture/promote authority epochs; only the physical runtime allocator
may do that. Explicit compatibility reducer injection retains its old behavior.

## Deliberately unfinished activation gates

This constructor must not be deployed as a complete operational-home cutover.
Existing adapters still contain unported label-only operations. In particular,
usage totals/analytics and generic session creation do not yet implement the
same physical original-source contract as session reads. `PhysicalTransport`
rejects those requests before HTTP rather than return another same-profile
home's totals or update an unowned projected row. This explicit refusal is a
safety boundary, NOT a successful implementation of terminal usage/transcript
consumer parity. Unsupported operations must be ported and qualified before
activation; do not replace refusals with empty results, compatibility fallback,
profile renaming or epoch allocation by a reader.

The daemon's selected-CP usage, transcript and settlement consumers remain a
separate required part of this card's qualification. They must consume real
physical-owner data and retain source-cleanup controls, not merely bypass a
SQLite tripwire. Historical soak waivers do not waive CI, review, identity,
source custody or correct terminal accounting.

Qualification files:

    bash scripts/run_tests.sh tests/persistence/aurora/test_physical_constructor.py \
        tests/persistence/aurora/test_physical_constructor_reader.py

These cover public SQLite vetoes, same-profile/distinct-home controlled epochs,
missing/malformed identity refusal, explicit-root ownership, read-only/closed
handles, no epoch promotion by worker registration, unavailable CP and the real
TCP original-record reader. Controlled wire tests are not real CP/PostgreSQL or
live-runtime acceptance. The existing broader adapter suite still needs migration
to the physical public contract; do not treat the focused green subset as CI.
