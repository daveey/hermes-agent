---
sidebar_position: 6
title: "Upstream Merge & Fork Parity"
description: "Biweekly upstream/main sync schedule, conflict & regression risks, and post-merge verification"
---

# Upstream Merge & Fork Parity

`daveey-hermes` (`Softmax-Universe/daveey-hermes`) tracks `upstream/main` on a strict biweekly schedule rather than ad-hoc pulls. Realignment merges touch shared files across the agent core, gateway, Electron Desktop app, and external plugins, so every sync runs through a repeatable dry-run, automated invariant gate, and live verification checklist.

## Biweekly Schedule (Never Ad-Hoc)

- **Cadence:** 1st and 15th of each month at **18:00 UTC** (`0 18 1,15 * *`, driven by `hermes-upstream-sync-dryrun.timer`).
- **No ad-hoc merges:** Never merge `upstream/main` into `daveey-hermes` outside the scheduled gate. Normal feature and bugfix development on `main` stays unlocked between sync windows.

## Pre-Merge Dry-Run (`git merge-tree`)

Always evaluate merge conflicts and high-churn files without mutating a live checkout:

```bash
git fetch upstream main --quiet
git fetch origin main --quiet
git merge-tree --write-tree origin/main upstream/main
```

Inspect every conflicted or shared-file hunk in a detached worktree (`git worktree add --detach ... origin/main`) before cutting a realignment PR. Pay special attention to files where upstream refactors overlap fork features—never resolve a conflict by blindly taking `upstream/main`.

## Regression Risks (Lessons from `#5059`)

During `#5059`, resolving shared-file conflicts toward `upstream/main` passed upstream unit tests while silently dropping fork behavior across four surfaces:

1. **Fork invariants & core contracts (`scripts/check_fork_invariants.py`):**
   - Sidebar defaults (`$sidebarShowAllSessions=true`, `$sidebarShowEmptyProjects=false`), `kanban_owner_*` partitioning, `pluginRest` scoping, text-encoded `[tool_calls]` hydration, Desktop fork shortcuts/keybinds, contributed titlebar tools drag-handle reservation, cold Aurora session control (`_authorize_aurora_cold_control`), shutdown turn-marker preservation (`_exit_keeps_turn_marker`), `startup_resume`, `class:*` auxiliary routing, and `session.title.suggest`.
   - Run `python3 scripts/check --only fork-invariants` (and `python3 scripts/check`) before opening the PR.
2. **Semantic & Aurora storage/control-plane drift:**
   - Verify no local SQLite `kanban.db` / `state.db` fallbacks or stale prompts slip back in when Aurora (`HERMES_AURORA_PRIMARY=1` / `HERMES_AURORA_KANBAN=1` / `control_plane.url`) owns state.
   - Run the Python suite via `scripts/run_tests.sh` (including `tests/persistence/aurora/`, `tests/gateway/`, `tests/hermes_cli/`, and `tests/tui_gateway/`).
3. **Desktop UI & Electron regressions (`vitest`):**
   - Run `apps/desktop` `vitest` unit and fork contract tests (covering statusbar compact tooltips/controls, sidebar filters/shimmers, keybinds, titlebar clusters, and Electron `api-transport` / preload contracts).
4. **`hermes-mods` plugin compatibility:**
   - Upstream changes to `plugins_cmd`, `web_routers`, `pluginRest`, or Aurora session/card schemas can break `daveey/hermes-mods` plugins (`session-panel`, `kanban`, `runners`, etc.) without failing core tests.
   - Run the `hermes-mods` plugin test suites against the merged core worktree before merging.

## Post-Merge Live Checklist

After the realignment PR lands on `main`, verify the live deployment end-to-end:

1. **Fork parity smoke check (`scripts/ci/smoke_fork_parity.py`):**
   ```bash
   python3 scripts/ci/smoke_fork_parity.py --ssh ubuntu@100.104.201.88
   ```
   Confirms `tui_gateway.startup_resume` is enabled, `hermes-mods` `session-panel` uses Aurora's canonical `'running'` status (not `'in_progress'`), and cold Aurora desktop control authorization succeeds (pass `--mutate-gateway` to also exercise live `session.mutate` RPC).
2. **`hub-required-plugins` verification:**
   Confirm all `hub-required-plugins` load cleanly on `hermes-hub` without import/API-version errors or degraded plugin status.
3. **`always-on` canary:**
   Verify the `always-on` gateway/canary health, session creation/resume, and message round-trip against Aurora without spurious errors or stalled turns.
4. **`Hermes.app` visual verification:**
   Rebuild/launch the packaged Desktop app (`Hermes.app`) and visually verify sidebar project/session filters, statusbar items & compact tooltips, contributed titlebar tools, session state shimmers, and Aurora session/Kanban panels.
