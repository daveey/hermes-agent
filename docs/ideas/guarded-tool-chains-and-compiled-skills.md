---
status: passed
critic_verdict: pass
critic_reason: V1 already merged in PR 5568; remaining consumer and comparative-worker evidence is not authorization for a duplicate primitive or V2.
priority: high
issue: null
source: "chengwu2020/HarnessMM, kevinb6e/pi-harnessmm"
created: 2026-12-08
routed_at: "2026-12-09T19:15:42+00:00"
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

## Critic disposition (2026-12-09)

Pass on new implementation of this proposal: V1 is already merged in
[PR #5568](https://github.com/softmax-universe/daveey-hermes/pull/5568),
merge commit `7f53df40a47db3cea2c7b4c584d051316e623f38`.
This is a duplicate-build disposition, not a claim that every original
acceptance box has been verified.

Evidence at audited main `b52352f228`:
- `tools/guarded_chain/tool.py:65-74` executes each step through the native
  terminal dispatcher; `:84-94` returns receipts and a first-failure result.
- `tools/guarded_chain/tool.py:37-40,51-61,86-87` persists fsynced, linked
  step certificates in a separate per-profile journal. That does not by itself
  prove canonical transcript or RL/SFT consumer ingestion.
- `tests/tools/test_guarded_chain.py` contains guard, failure, timeout,
  workspace-refusal and approval-refusal coverage. This critic pass inspected
  the source; it did not rerun the implementation test suite.

Required invariant: preserve per-step safety, approval and workspace checks;
do not infer model-round-trip savings from `step_count` (executed steps).

Suggested mechanism for any later follow-up: first identify a concrete trace
consumer and measure a comparable real worker workload. Scope consumer
integration or declarative V2 recipes as separate proposals, with their own
evidence and approval, rather than rebuilding the shipped V1 tool.
