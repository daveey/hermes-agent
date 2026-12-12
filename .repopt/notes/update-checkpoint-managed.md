# Managed checkpoint install

Required invariant: opt-in managed workers can publish a completed-tool checkpoint
and resume its original request without replaying input or tools. Absent opt-in,
opt-out, and pending human prompts preserve ordinary execution. Replacement install
failure cannot fall back to a new turn. Daemon owns artifact retirement and the
ordinary CP TTL wait; core only installs the owner and claims continuation once.

The managed adapter uses lazy AuroraTransport resolution, not an eager raw
ControlPlaneClient, so supervised profiles with only aurora-cp.env behave like
ordinary persistence. The real-construction regression test resolves that file
with all CP endpoint/token exports removed; no CP client/transport mocks.

Acceptance: scripts/run_tests.sh for install/owner/driver/cut/pause_resume and
managed-turn contracts; companion daemon scripts/update_handoff_acceptance for
PG17 HTTP two-artifact, separate-process handoff and post-retirement recent-input
abort. No new scheduler, fencing or succession machinery.
