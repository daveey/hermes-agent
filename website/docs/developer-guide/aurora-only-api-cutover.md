# Aurora-only API auxiliary-state cutover

## Required invariant

Production Hermes never opens a SQLite engine or silently selects a local or
memory fallback. An existing API request identity with a running or unknown
outcome must not become a new execution. A CP outage remains a typed refusal.
Historical session backfill and passive observation windows are not required
for this cutover; they are not substitutes for preserving operational API
identities.

A retained `response_store.db` or `runs_idempotency.db` with no corresponding
Aurora document deliberately refuses API admission. Even an empty source needs
an explicit cutover. Gateway adapter construction itself does not acquire the
Responses CP document; the first routed storage operation acquires it off-loop.

## Suggested mechanism

Use the explicit offline importer only after installing the Aurora-only runtime
and verifying no old incarnation can write the auxiliary source. Inspect the
actual gateway/API process ownership and open source handles; a successful
service restart alone is not proof that every old process relinquished them.
The importer does not stop processes, fence old writers, or certify this
precondition. Reuse the existing owning gateway/update controls rather than
inventing a parallel process-exclusion mechanism.

1. Retain the original complete DB/WAL/journal generation. Do not rename or delete
   active source files. Make a separate, checkpointed standalone snapshot after
   verified old-writer release, and retain its SHA-256 digest. The importer
   rejects source sidecars rather than silently ignoring committed WAL data.
2. Authenticate to the normal owner-scoped CP using the existing physical install
   identity. Do not mint/copy an identity as part of this procedure.
3. Import each named snapshot explicitly:

   ```sh
   python -m persistence.migrations.api_state \
     --home /absolute/owning/home --kind responses \
     --sealed-source /absolute/retained/response-snapshot.db \
     --source-sha256 <snapshot-sha256>
   python -m persistence.migrations.api_state \
     --home /absolute/owning/home --kind runs \
     --sealed-source /absolute/retained/run-snapshot.db \
     --source-sha256 <snapshot-sha256>
   ```

The importer reads only the supplied migration artifact. It imports cached API
bodies, conversation pointers, fingerprints, admission IDs, output ordering and
run-status identities. It creates an absent destination under the CP metadata
revision while preserving unrelated metadata. It never overwrites a differing
existing document, deletes a source, or retries an unknown publication outcome.
A repeated identical import is harmless; after normal runtime changes it refuses
rather than rewinding state. Retained original files can remain in place once
the destination exists. Missing/corrupt/unsealed sources remain a refusal.

## External SQLite conveniences

The same no-engine boundary applies to external files, not only Hermes state.
This build retires direct `.db`/`.sqlite`/`.sqlite3` document extraction, saved
browser-login database enumeration and Chromium auth-database snapshotting.
Export a database to text with an offline inspection tool before using
`read_file`; use an existing CDP browser connection instead of a raw profile
snapshot; configure a supported vault backend for saved credentials. Non-database
auth artifacts and ordinary browser/CDP operations remain supported.

Legacy extraction/snapshot contract tests explicitly install historical oracles
from `tests/_fixtures/external_sqlite.py`. Production refusal tests do not install
those oracles and veto engine acquisition while checking source preservation.
They are not a runtime backend, compatibility fallback or exception to the guard.
