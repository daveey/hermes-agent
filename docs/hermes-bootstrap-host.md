# Realignment host bootstrap

`scripts/hermes-bootstrap-host` cuts over an existing, drained Linux worker/hub or
macOS mini. It is not an unattended fleet updater. Run it from a separate shell,
not from the worker/gateway being migrated. Drain admission and stop unrelated
checkout writers first. It does not restart the worker daemon or gateway.

## Invocation

Use a Python interpreter from the installed Hermes dependency environment (with
`ruamel.yaml`), not a bare OS Python. `HERMES_HOME` selects the installation home;
`HERMES_BIN` selects the installed launcher, defaulting to
`$HERMES_HOME/hermes-agent/.hermes/bin/hermes`. Resolve the managed interpreter via
`$HERMES_BIN --print-runtime-command` (first JSON argv element); import
`hermes_bootstrap` when using that raw store interpreter so its dependencies are
selected, or use the dependency environment interpreter directly.

    /path/to/hermes/dependency/python scripts/hermes-bootstrap-host --role worker --ref <full-sha> --dry-run
    /path/to/hermes/dependency/python scripts/hermes-bootstrap-host --role worker --ref <full-sha>

Roles are `worker`, `hub`, and `mac-mini`. `--ref` defaults to
`realign/upstream-v2`; full 40-character SHAs and origin branch names are supported.
A real execution backs up before fetching, updates the remote branch explicitly,
then resolves an immutable commit and requires it to be an ancestor of
`origin/realign/upstream-v2`. A dry run uses cached refs only: it never fetches,
creates backups, provisions Python, runs plugins, writes config, or calls a
service manager. Fetch refs separately if the desired commit is not cached.

Control-plane URL comes from `HERMES_CONTROL_PLANE_URL`, then
`HERMES_AURORA_CP_URL`, then existing `control_plane.url`. Inference URL comes from
`HERMES_POOL_LLM_BASE_URL`, then `pool_llm.base_url`. Missing endpoints fail closed.
The existing `control_plane.token_env` is retained; if absent it selects a populated
supported token env name, defaulting to `HERMES_CONTROL_PLANE_TOKEN`. Token values
are never copied to config. Existing model selection is preserved, including a
legacy scalar model name. Provider becomes `pool-llm`; fork/upstream merge is off.

The Category (B) policy is the empirical 54-plugin hub audit supplied on card
`t_de673f6d9a734622`. Only already-enabled audited plugins remain enabled. Existing
disables win; no installed plugin files are removed. Category (A), including
`throughput`, `session-mentions`, and `kanban-honest-done`, is disabled. Unknown
plugins are not silently trusted; review additions before expanding the policy.

Worker/hub legacy timers are disabled and stopped in both systemd scopes when
installed, including paired services to prevent an in-flight update racing the
checkout. Unit files are retained. Workers also stop/disable the legacy gateway
and install the `HERMES_WORKER_RESOLVE_CLASS_ROUTES=1` user-service drop-in, then
reload definitions without restarting the daemon. macOS persists a launchctl
disable override and boots out `com.daveey.hermes-sync`, retaining the plist.
A logged-in GUI domain is required on macOS; run as that user. Linux system units
require appropriate service-manager authority; a permission failure is fatal.

Managed worker launchers are retained, including symlinks and their external
`installs/` dependency generations. No local `.venv` is forced over a managed
launcher. If no launcher exists, an existing local venv is reused or a fresh one
is built by the repository's frozen PM builder and a local wrapper is created.
Validation exercises CLI help, chat help, and eager plugin discovery with the
resolved runtime interpreter. It does not send an inference request or claim an
end-to-end chat canary; the rollout owner must verify real card settlement/chat.

## Backup, retry, and rollback

The default backup root is `$HERMES_HOME/backups/host-cutover`; override with
`--backup-dir`. Keep it outside the checkout. Each private immutable snapshot has
`checkout.bundle` (verified, including detached HEAD history), original
`config.yaml` if present, original launcher bytes, and `manifest.json` with the
original HEAD/ref and a seven-day minimum retention timestamp. No automatic
pruning occurs: retain these files for at least seven days and until the rollout
is accepted. A shallow clone may not yield a standalone bundle; backup failure
aborts before modifying checkout/config/services.

A pending marker records the original rollback directory before fetch or service
changes. Failed retries reuse that original snapshot, not the partially changed
host. A success receipt records the target/config digest and rollback path;
repeated successful execution retains the same snapshot. Neither a failed run nor
a retry deletes a backup. No automatic rollback restarts services: on failure,
leave admission drained, inspect the named backup, and restore deliberately.

For a failure after cutover, inspect `manifest.json` and:

    git -C "$HERMES_HOME/hermes-agent" fetch /absolute/backup/checkout.bundle HEAD
    git -C "$HERMES_HOME/hermes-agent" checkout --detach <manifest-head>

If the manifest has a nonempty `ref`, restore that branch only after checking it
still points at the original HEAD. Restore config bytes from backup (or remove a
newly-created config if `config_existed` is false). Restore launcher bytes or the
recorded symlink if the bootstrap created/replaced one. Remove the new worker
class-route drop-in if returning to the legacy runtime; restore any prior
operator-owned drop-in from its backup. Service enablement is operator-controlled:
only re-enable the legacy units/LaunchAgent that were enabled before draining,
then reload and restart the intended supervisor. Do not blindly enable everything.
After confirming rollback, remove `bootstrap-host.pending.json` and the success
receipt before a new cutover attempt. Preserve the rollback directory.

Focused isolated verification:

    scripts/run_tests.sh tests/scripts/test_hermes_bootstrap_host.py
