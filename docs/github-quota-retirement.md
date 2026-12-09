# Gateway startup after GitHub quota ledger retirement

Required invariant: GitHub is the quota authority. Gateway startup must not
invoke the retired `github_quota.py`, read a quota ledger, contact the quota
Control Plane routes, or require cooperative-ready proof. Ordinary profile,
configuration, singleton, authentication and lifecycle checks remain in force.

The shared `_start_gateway_runtime` funnel no longer imports the former quota
readiness gate. Historical `github-quota-cp-required.json` and
`audit.sqlite.exclusive-intent.json` files have no gateway-admission meaning in
this core version. They are retained unchanged; this is not a migration,
replay, deletion, or proof about old processes' outstanding work.

Suggested upgrade mechanism:

1. Land this companion core retirement before ops PR110, which removes the
   helper and distributes stateless `gh` checking.
2. Deliver this core through the normal updater before removing a helper on a
   home whose installed core still enforces the old quota-readiness gate.
   Verify the installed core source, not merely the remote main SHA. Existing
   immutable helper bundles and historical markers need not be deleted.
3. Let existing gateways and supervisors finish through their ordinary
   lifecycle. No restart, forced drain, marker removal, or forged CP readiness
   is part of source delivery.

An already-loaded old gateway is not changed by this commit. A source merge
is not fleet turnover proof. In particular, preserve normal updater ordering
for retained armed homes: an old core can still refuse startup after a helper
is removed. Ops installers that retain old helper files/bundles do not need to
remove them to retire new callers.

`tests/gateway/test_retired_quota_startup.py` exercises the real runtime entry
through configuration resolution with retained promise/intent files, absent
or refusing helpers, and an unarmed control. It checks that artifacts are
untouched and that ordinary missing-configuration failure is preserved.
