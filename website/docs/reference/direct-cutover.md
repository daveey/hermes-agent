# Explicit direct-cutover initialization

This operator source route prepares one Linux persistent or isolated home for
physical-owner Aurora persistence without importing historical SQLite rows.
Historical SQLite remains in verified evidence custody; it is not copied into CP.
Deploy the compatible control-plane direct-cutover API before using this route.

Quiesce SQLite writers before preparation. Name the existing canonical absolute
home and install root explicitly; symlink aliases and duplicate options refuse.
Initialize a root missing its install_id first, then name each profile separately.
A profile never mints its root's identity. For an isolated launcher home, both
arguments name that isolated home. There is no fleet-wide mint or implicit home.

    hermes --run-module hermes_cli.direct_cutover initialize \
      --home /absolute/install-home --root-home /absolute/install-home \
      --evidence /absolute/durable-evidence/unique-home-backup

For a profile, --home names /absolute/install-home/profiles/name and --root-home
still names /absolute/install-home. Use a separate new evidence directory.
The configured control-plane URL and bearer token use the existing CP client;
no credentials are accepted on the command line and no Host spoofing is used.

Preparation copies every existing state.db* regular file, fsyncs each copy,
compares SHA256 and source inventory before/after copying, and retains a durable
manifest. Any changed source refuses before identity minting or CP publication;
keep failed evidence and retry with a new directory after quiescing the writer.
Empty homes retain an explicit empty manifest. No SQLite connection is opened.

An existing install_id is read literally and never regenerated or normalized.
An absent ID is published exclusively only for the exact explicitly named root.
The local .direct-cutover.json receipt binds the owner, evidence digest and stable
initializer instance before the HTTP write. Rerun with the same arguments after
an unknown network outcome; the CP ensure verifies without resetting populated
ready domains. Changed identity, evidence or backup bytes refuse.
Never remove the receipt to evade a refusal. A failure after backup but before
receipt publication retains the backup for operator inspection.

The authenticated CP ensure atomically certifies only missing EMPTY original,
graph, transcript and usage domains. It preserves existing qualified rows,
revisions, raw bytes, sequences and epochs, and refuses nonempty unqualified
domains. Ensure allocates no runtime epoch. The explicit operator subsequently
uses the ordinary physical runtime allocator only when no epoch exists, then
probes readiness. It never rekeys another physical owner. Installations may share
path spelling; their install IDs keep them independent.

The installed canonical readiness probe performs no initialization or local writes:

    hermes --run-module hermes_cli.direct_cutover probe \
      --home /absolute/install-home --root-home /absolute/install-home

JSON ready=true requires all existing original/graph/transcript/usage readiness
markers and a current physical epoch. The probe returns that current epoch, not
a copied remote override. Initialization also runs this probe before reporting
success. Neither command changes provider selection, quarantines databases,
restarts a gateway, imports history, or modifies worker update/census custody.
Those activation steps remain with the operator/rollout owner. Keep evidence
outside temporary workspaces: it is the retained historical sole copy after
subsequent quarantine/removal of live SQLite files.

Isolated launchers call the same implementation through
`hermes_cli.aurora_bootstrap.ensure_home(home, initialize_identity=False)` after
propagating their seed install_id. The helper accepts explicit root_home and
evidence keywords. It uses the canonical root resolver and root/profile CP env
files, requires explicit evidence for existing state.db*, and retains an empty
manifest for virgin homes. Missing identity is refused unless explicitly
authorized with initialize_identity=True. This launcher call performs ONLY the
shared /v1/coordination/bootstrap/ensure operation, never epoch allocation; normal
runtime boot allocates its own epoch afterward. The canonical shared wire fixture
is reference/coordination-bootstrap-ensure-v1.json (also consumed by CP/daemon).
