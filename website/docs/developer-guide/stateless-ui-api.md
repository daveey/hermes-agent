# Stateless Desktop HTTP listener

`hermes-ui-api` is an independently restartable, HTTP-only listener for
`/api/plugins/*` and `/api/profiles` (including its subpaths). It does not start a
messaging gateway, chat/PTY/WebSocket server, agent turn registry, cron scheduler,
MCP discovery, or the dashboard's restart/drain lifecycle.

## Required invariants

- UI process retirement must not interrupt an agent turn. Agent execution and its
  canonical transport stay in the existing gateway; this service owns no turns.
- Use the existing dashboard session credential and loopback Host validation.
  Never expose an unauthenticated UI API or forward gateway-native tickets to it.
- Keep profile selection and plugin consent at the existing request-scoped seams.
  User plugins still require explicit enablement; disabled wins; project plugin
  Python is never imported. Existing `plugins.isolation` policy is preserved.
- Aurora remains the authority when selected. The service reuses the existing
  profile/session and Kanban Aurora readers/writers, including unavailable/error
  behavior, rather than maintaining a second local state store. Installed
  hermes-mods dashboard APIs are discovered through the normal plugin roots and
  symlinks, not through a hardcoded source checkout.

## Suggested mechanism

Prepare the normal Hermes runtime with the `web` extra, then run:

    HERMES_DASHBOARD_SESSION_TOKEN=file:/path/to/private/session-token hermes-ui-api --port 9151

The equivalent source-tree entrypoint is:

    python -m hermes_cli.ui_api --port 9151

Use `HERMES_HOME` to select the deployment home as for other Hermes entrypoints.
Reuse the securely provisioned dashboard credential; do not put its value in an
argv, URL, committed unit file, or public log. Clients send
`X-Hermes-Session-Token` or `Authorization: Bearer ...`.

The process binds only loopback (`127.0.0.1` by default). Non-loopback binds are
refused, proxy headers are disabled, and gateway-native tickets are refused
rather than silently falling back to another credential. This initial extraction
does not add a second native-ticket issuer or cookie sign-in service. A future
client/proxy cutover must preserve the owning gateway's authentication policy.
No existing Desktop routing, listener ports, always-on supervision, or deployed
services are changed automatically by installing the entrypoint.

`GET /healthz` returns `{"ok":true,"service":"hermes-ui-api"}` once the listener
can accept requests. It is a liveness check, not an Aurora readiness assertion:
route definitions load on the first authenticated UI request, plugin backends
mount on demand, and their storage failures retain their normal response codes.
The first data request can therefore take longer than the sub-second cold-listen
budget. Unknown non-UI routes are not served. Plugin WebSockets and chat stay on
the existing gateway, not this HTTP-only listener.

Restart this process through its own supervisor on the same port after updating
UI/core/plugin bytes. SIGTERM closes the HTTP listener without entering an agent
drain. In-flight HTTP writes can have unknown outcomes on interruption; callers
must retain the existing idempotency/unknown-outcome rules, not replay writes
blindly. Long-running work belongs in the canonical worker/gateway, not a plugin's
in-memory background task. Legacy third-party plugins remain trusted Python and
must obey that contract; this listener is not a Python sandbox.

## Verification

    scripts/run_tests.sh tests/hermes_cli/test_ui_api.py

The suite exercises real HTTP profile and installed-plugin routing, runtime
consent changes, absence of turn-server imports on these paths, credential/Host
refusals, a fresh subprocess's health response in under one second, and clean
SIGTERM exit in under one second. The explicit performance smoke assumes a
normally scheduled worker; it does not claim a CPU-starved host can meet a
wall-clock SLO. Profile and plugin regression suites also cover the legacy
listener, which remains supported during Phase 1.
