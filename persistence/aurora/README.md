# Aurora session adapter

`persistence_assembly` selects this backend for a home whose own `config.yaml`
sets `persistence.provider: aurora`. An unconfigured sibling remains on SQLite.
Either existing cutover flag `HERMES_AURORA_PRIMARY=1` or
`HERMES_AURORA_SESSIONS=1` still overrides the configuration for every home.
No setting means the unchanged SQLite backend. The adapter uses the existing
`hermes_cli.control_plane.ControlPlaneClient` URL/token configuration.
The provider is read without home initialization from the exact persisted file,
not inherited from a frozen prompt/runtime snapshot; unreadable or malformed
configuration refuses rather than falling back to SQLite.

This selects newly assembled stores, not an online migration. Existing bound
handles retain their backend until released. Before operational activation,
provision the destination, independently prove full identity/key/content parity,
and arrange the live writer handoff and catch-up. Changing configuration alone
does not do those things. Explicit file reader/admin doors still name SQLite;
use disposable copied bundles for retained-source audits, not watched originals.

The supported surface is intentionally small:

- sessions: create (PUT upsert), get/resolve/summary, list/count, title/model,
  archive/pin/hide/read flags;
- messages: append and ACTIVE/ALL transcript reads, including paging;
- runtime: allocate/read the profile's authority epoch through the control plane;
- state_meta: durable host-local bookkeeping and atomic compare-and-set;
- async calls use the standard awaitable repository view;
- health probes perform a GET listing with limit=0.

No local conversation database, mirror, transcript cache or fallback is created.
Only state_meta uses the explicit host-local `aurora-coordination.db`, retaining
the legacy `coordination(namespace,key,value)` schema and JSON string values.
It contains no sessions table or session foreign keys. Remote repository failures
never open this auxiliary file. Unsupported repositories/verbs raise
CapabilityUnsupported. Read-only handles reject writes and never create files.
An explicitly named database file still denotes SQLite for reader/admin access;
profile-scoped remote admin returns AdminUnsupported.

Wire contracts are the control plane's routes/sessions.py:
GET /v1/sessions, GET/PUT/PATCH /v1/sessions/{id}, and
GET/POST /v1/sessions/{id}/messages. Reads send the handle's profile_name;
create rejects foreign-profile ids/specs, append checks ownership and disables
auto_create_session, and update first resolves the scoped session.

For a selected Aurora home belonging to an existing physical install (`install_id`
at the scope-derived install root), the public constructor binds the existing ID
and canonical profile home to Context. Runtime epoch allocate/read use
`/v1/coordination/runtime/{epochs,latest}`, never the legacy profile-only epoch
route. Named profiles share the install ID but retain distinct physical homes;
the launch profile and profile label cannot select another owner. Invalid or
unreadable existing identities refuse; no ID is minted. Disposable homes without
an install ID retain the legacy adapter contract. Neither CP failure nor an
unknown acknowledgement falls back to that contract or SQLite. This does not
change per-home provider activation or switch PRIMARY globally.

Epoch allocation refuses a foreign host-local gateway ownership lock before HTTP.
All other runtime verbs still refuse; epoch support alone is not authority boot
or recovery acceptance, and authority_fences/durable_admissions stay false.

This is not a complete gateway persistence replacement: turn leases, durable
admissions, usage, search, delete/retirement and other repositories explicitly
refuse. Callers requiring those capabilities need further ports before cutover.

Important server-contract differences: PUT is an upsert and can replace source
metadata; title uniqueness and multi-row lineage flag updates are not atomic;
profile ownership prechecks are not transactional server fences. Session listing
does not collapse compression continuations. DISPLAY transcript projection and
lease-fenced append are unsupported. Structured content uses JSON text marked
with metadata.content_encoding=json, not SQLite's NUL-prefixed codec.

Run the loopback HTTP contract tests with:

    bash scripts/run_tests.sh tests/persistence/aurora/

The remote contract tests use the real client and assembly and prohibit SQLite
connections. Auxiliary metadata tests explicitly allow only its separate store
and verify legacy-format durability, profile isolation, read-only behavior,
literal-prefix semantics and competing compare-and-set writers.
Live validation must be GET-only against an existing control plane; never create
or append smoke-test records in production.
