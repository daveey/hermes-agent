# SQLite engine regression guard

Run `python3 scripts/check_sqlite.py` on the tracked candidate. The scanner and
behavior controls follow control-plane PR #525. Python engine imports, aliases,
literal dynamic imports and subprocess engine calls are rejected outside exact
reviewed source exceptions. Shell/JS/TS sources use the same conservative textual
policy; this is a regression guard, not a sandbox or whole-program proof.

`test_patterns` is for test source only. Migration sources and external product
integrations are listed by exact filename and reason. Do not add operational
runtime modules to the allowlist to conceal a fallback.

The cutover branch intentionally remains red until legacy production imports
have been removed. `docs/sqlite-removal-core.md` describes the invariant, current
mechanism and verification still required. Passing selected behavior controls
is not a whole-repository pass or a deployed-fleet claim.
