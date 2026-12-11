---
status: idea
priority: high
issue: null
source: "NeurIPS 2026 AgenticOS Workshop (arXiv:2608.31057, arXiv:2609.24971, arXiv:2610.28093, Keep the Receipts, STRATA)"
created: 2026-12-11
---

# Type-Aware Working-Memory Quarantine, Provenance Guards & DolphinBench Evals

## Problem / Motivation

Hermes compaction (`agent/context_compressor*.py`) and persistent memory (`agent/memory_manager.py`, `deja`) currently lack three safeguards measured in the NeurIPS 2026 AgenticOS Workshop:

1. **Tool outputs vs. code artifacts behave asymmetrically (`arXiv:2608.31057` — *Measure Before You Manage*):** Across 55 SWE-bench Lite trajectories, tool outputs are 55.5% of context volume (0.673 compression ratio) whereas code artifacts are 28.3% of volume yet drive 38.9% of retention cost (0.150 compression ratio). Nominal context caps diverge up to **88.8%** from actually delivered context, and auxiliary per-object LLM importance/summary scorers inflate wall time **+40–50%** (285 aux calls / 8 runs) with no statistically significant gain on held-out repos.
2. **Hard deletion destroys multi-session recall (*Keep the Receipts*):** Across LongMemEval, LoCoMo, and FactConsolidation, deleting "superseded" turns drops accuracy **-15.2 pts** (**-17.3 pts** multi-session); token-matched refill recovers only 3.2/14.4 pts, and flat `CURRENT`/`OUTDATED` tags add only +0.8 pts.
3. **Unfenced recall & missing memory evals (`arXiv:2610.28093` — *ClawMMU*; `arXiv:2609.24971` — *DolphinBench*):** Untrusted external observations can bleed into privileged tool arguments without `Evidence` vs. `Policy` boundaries, while DolphinBench directly benchmarks Hermes (`Hermes + GPT-5.6-Luna + Mem0` at **70.67%**, +5 pp over built-in memory, 37.69s vs. 44.35s median latency, $96.21 vs. $61.48 cost across 600 action-verified ~500k-token tasks) without an equivalent Hermes-native 3-axis Pareto harness.

## Proposed Design

1. **Type-aware, pointer-recoverable compaction (`recall_object`):**
   - In `agent/context_compressor_prune.py` and `agent/context_compressor*.py`, classify working-memory objects by type: evict bulky verbose tool outputs aggressively behind a typed reference (`recall_object` / persisted receipt pointer) while preserving code-artifact file/line-range pointers.
   - Instrument the 4 measurement levels from `arXiv:2608.31057` (*stored*, *delivered*, *management work*, *outcome*) so delivered context and compaction overhead are directly observable.
2. **Below-divider dated quarantine tier (never hard-delete) + evolutionary `supersedes` chains (*STRATA*):**
   - Replace destructive deletion of contradicted or older user decisions/facts in Hermes compaction, `agent/memory_manager.py`, and `deja` with a **below-divider dated quarantine tier** (which matches or beats `CURRENT`/`OUTDATED` labeling under resolver error $\epsilon \in [0, 0.5]$).
   - Link evolving preferences/decisions with `supersedes` and `valid_from`/`valid_until` edges (*STRATA*, which reaches 61.6% `PersonaMem` and 86.4% `LongMemEval`, +6.8 pp multi-session recall), resolved asynchronously off the hot turn path.
3. **`Evidence` vs. `Policy` provenance guards (*ClawMMU*):**
   - Tag memory and context entries with `(owner, scope, origins, authority)` and enforce $\min$-authority inheritance on `derive`/compaction so untrusted `Evidence` (tool stdout, web/MCP payloads) never lifts into `Policy`, paired with out-of-band revocation counters and per-argument `authorize` checks on external tool calls (`gh`, `token-broker`, terminal).
4. **DolphinBench 3-axis Pareto evals for Hermes memory & `deja`:**
   - Add a counterfactual, dual-verified action benchmark suite under `evals/` (tasks passing with oracle history and failing without it, using streaming updates rather than offline batch ingestion) scoring **accuracy × total cost × median latency**.

## What Not to Take / Non-Goals

- Do **not** add per-object auxiliary LLM importance or relevance scorers inside working-memory pruning (+40–50% wall-time regression for zero held-out gain).
- Do **not** break per-conversation prompt caching mid-turn by mutating earlier prompt prefixes outside normal compression boundaries.
- Do **not** hard-delete superseded receipts in `memory_manager` or `deja`.

## Acceptance Criteria

- [ ] Compaction separates tool-output eviction (pointer-recoverable via `recall_object`) from code-artifact range pointers and emits 4-level working-memory telemetry (*stored*, *delivered*, *management work*, *outcome*).
- [ ] Superseded memory facts move to a dated below-divider quarantine tier with `supersedes` / `valid_from`–`valid_until` lineage instead of deletion.
- [ ] External tool-call authorization rejects `Evidence`-tainted arguments for `Policy`-tier actions and honors out-of-band revocation counters across checkpoints.
- [ ] `evals/` includes a counterfactual DolphinBench-style streaming harness reporting the 3-axis Pareto frontier (accuracy, total cost, median latency) for Hermes built-in memory and `deja`.
