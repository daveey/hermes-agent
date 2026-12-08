---
status: ready
priority: high
issue: null
source: "chengwu2020/HarnessMM, kevinb6e/pi-harnessmm"
created: 2026-12-08
---

# Guarded Tool-Call Chains (`run_guarded_chain`) & Trace Replay Tags

## Problem / Motivation

Kanban worker leaf runs spend a large fraction of their model round-trips and tokens on deterministic, mechanical tool sequences: `git fetch` -> rebase -> build -> lint -> targeted tests -> `git status` -> commit/push -> PR status check. Today, every step wakes the LLM to inspect a passing exit code and emit the next obvious command.

HarnessMM (`chengwu2020/HarnessMM`) and its lightweight `pi-harnessmm` port show that eliminating the "call the model after every passing tool result" pattern saves ~30% tokens even against strong harnesses (Codex) on repeated task families, while handing control back to the model on the first guard failure.

## Proposed Design

1. **V1 primitive — `run_guarded_chain` tool (no graph machinery):**
   - Expose a bounded tool (or structured mode on the terminal toolset) that accepts an ordered list of steps (`name`, `command`, optional `cwd`, `timeout_s`) plus a deterministic `guard` per step:
     - `exit_code` (default `0`)
     - optional `stdout_regex` / `stderr_not_regex`
     - optional `file_exists` / `non_empty_diff`
   - Execute steps sequentially through the native terminal backend without waking the model while guards pass.
   - Short-circuit on the **first guard failure** and return compact receipts for all passed steps plus the full failing step output/exit code so the model immediately debugs the failure.
   - Enforce existing workspace/approval/command-safety checks on every step before execution (no guard bypass).

2. **Trace replay certificates for RL/SFT & ROI hygiene:**
   - Tag every natively executed chain step in the session transcript / tool-call metadata with a structured certificate (`execution_mode: "guarded_replay"`, `chain_id`, `step_index`, `guard_passed`).
   - Because replayed steps involve no per-step LLM policy decision, downstream RL/SFT pipelines (`hermes-coach-data`) and `repopt` `skill_roi` can filter them out cleanly without corrupting credit assignment.

3. **V2 follow-up — declarative guarded skill recipes (separate PR after V1):**
   - Allow high-frequency Hermes skills to bundle an optional declarative guarded recipe (`steps.yaml`) alongside `SKILL.md` so repeated skill procedures replay deterministically and fall back to the LLM only when a guard fails.

## What Not to Take / Non-Goals

- Do **not** build HarnessMM's offline RSI graph-evolution meta-optimizer (its 87% headline is against a weak DeepSeek baseline; against strong harnesses most of the gain comes from simple guarded chaining).
- Do **not** force guarded chains onto open-ended planning, architecture, or exploratory debugging turns (where HarnessMM saw only ~12% savings on GAIA2).
- Do **not** weaken command approval or sandbox boundaries for chained steps.

## Acceptance Criteria

- [ ] `run_guarded_chain` tool implemented with deterministic per-step guards, short-circuit on first failure, per-step timeouts, and existing safety/approval checks.
- [ ] Unit tests cover: all-pass chain, mid-chain failure short-circuit, regex/file/diff guards, timeout handling, and approval rejection.
- [ ] Tool receipts and persisted session trace spans include structured `execution_mode: "guarded_replay"` + guard verdict metadata.
- [ ] Smoke-verified on a real Kanban worker build/lint/test sequence showing reduced model round-trips (`step_count`) with no regression in failure diagnostics.
