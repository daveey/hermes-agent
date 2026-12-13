# Aurora lane policy

When `control_plane.url` (or the existing `HERMES_AURORA_CP_URL` override) is
configured, the `lanes` toolset is available to new Hermes sessions. It reuses
Aurora authentication; there is no local policy fallback.

- `lanes_describe` discovers switch descriptions and allowed values from CP.
  Schema payloads are cached by endpoint, authentication scope and schema version;
  discovery revalidates the version so a CP deployment is visible immediately.
- `lanes_view` reads one lane, or all lanes if `lane` is omitted. Read `revision`,
  effective values, `overridden_by` and `manager` before changing policy.
- `lanes_set` requires `changes`, `reason`, `expected_revision` and an explicit
  boolean `dry_run`; `ttl_seconds` is optional. Preview with `dry_run: true`,
  then explicitly apply with `dry_run: false` against the read revision. Missing
  fences or modes are refused before any policy request. The CLI also requires
  `--expected-revision`; pass `--dry-run` to preview (omitting it applies).
- `lanes_trigger_role` triggers a role through CP. Use an `idempotency_key` for
  bounded one-shot roles, as required by CP.
- `lanes_history` reads the policy audit trail.

Tool writes use `agent:<profile>:<session_id>` attribution, not a caller-supplied
human actor. Agent tool writes require the runtime caller session, never a task-ID
or CLI fallback. Enable the toolset with `hermes tools enable lanes` for the
selected profile; existing session prompts remain unchanged until a new session.
CP remains the owner of switch validation and authority: agents
cannot change human-only controls. Complete 403, 409 and 422 bodies are preserved
in the result's `detail` field, including conflict readbacks. Lanes remain
uncapped: numeric concurrency-cap writes are refused and JSON nulls are never
converted to zero or omitted.

The same operations are available beside the existing `show` and `held` commands:

```sh
hermes kanban lanes describe --json
hermes kanban lanes policy my-lane --json
hermes kanban lanes policy --json
hermes kanban lanes set my-lane --changes '{"roles.dials.accelerate":"high"}' \
  --reason 'Preview manager cadence' --ttl-seconds 600 --expected-revision 3 --dry-run --json
hermes kanban lanes trigger my-lane scout --idempotency-key unique-request --json
hermes kanban lanes history my-lane --limit 50 --json
```

CLI writes use the selected profile and `HERMES_SESSION_ID` when present, or
`cli` as the session identifier. CLI policy output is JSON even without `--json`;
with `--json`, errors also have a machine-readable status and full detail body.
Switch names and values in examples are illustrative; always discover the
current schema rather than copying a local list.
