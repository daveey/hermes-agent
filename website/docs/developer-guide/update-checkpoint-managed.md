# Managed-worker update checkpoints

The managed worker can pause after a completed tool batch and resume the same
request in a replacement artifact. This is disabled by default. To opt in, set
`gateway.update_checkpoint: true` in the owning profile's `config.yaml`.
An absent or false setting refuses installation; opting in alone does not
schedule updates or create checkpoint work.

The companion worker daemon supplies `update_checkpoint_v1` in the managed-worker
bootstrap or an `update.pause` control frame. The spec binds the session,
admission, holder, epoch and generation to the original request. `update.disable`
opts that turn out. Pending approval or clarify prompts prevent a post-tool cut.
An original turn continues normally when optional installation or pause fails;
a replacement cannot fall back to replaying the original user input.

The worker installs `ManagedCheckpoint` with the ordinary lazy `AuroraTransport`.
Endpoint and credentials use the same profile resolution as persistence,
including `aurora-cp.env` when a supervisor exports no CP variables. No separate
checkpoint credential configuration is needed.

The worker publishes the original request and complete tool results before
emitting `update.paused`. The daemon retires the original, waits for the ordinary
60-second Postgres lease, then launches the replacement artifact. The replacement
continues the captured loop through a one-shot CP dispatch claim: it does not
submit new user input or re-execute the completed tool batch. Duplicate dispatch
is silent. Recent input aborts the handoff. The daemon strips Kanban worker
environment from the resumed process.

The daemon's explicit handoff entry point is supplied by
`daveey-hermes-worker-daemon`; this core setting does not enable that entry point.
Its PG17 acceptance harness uses two artifact snapshots in separate OS processes,
real CP over HTTP, and disabled scheduling. Core regression tests live in
`tests/agent/test_update_checkpoint_managed_install.py` and the existing owner,
cut, driver and pause/resume suites. Run them with `scripts/run_tests.sh`.
