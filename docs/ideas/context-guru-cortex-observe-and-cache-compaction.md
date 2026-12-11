---
status: idea
priority: high
issue: null
source: rossoctl/context-guru & rossoctl/cortex (Apache-2.0)
created: 2026-12-11
---

# ContextGuru `observe`/`conservative` proxy evaluation, `pre_expiry` cache-aware compaction, and Cortex placeholder-credential injection

- **References:**
  - [`rossoctl/context-guru`](https://github.com/rossoctl/context-guru) (presets, `observe` mode, `pre_expiry` cache-aware summarization, `1-hour-on-wait` cache tiering, history-driven tool deferral, `/insights` unused-tool cost attribution)
  - [`rossoctl/cortex`](https://github.com/rossoctl/cortex) (`observe` vs. `enforce` per-plugin rollout, `static-inject` / `token-exchange-aiac` placeholder-to-real credential injection, `cortex observe` live subagent timeline)

## Problem / Motivation

Long-running Hermes sessions (and autonomous Kanban worker pools routed through `hermes-pool-llm`) incur avoidable LLM spend from three sources:

1. **Cache-busting compaction:** Compacting or rewriting earlier turns while a provider prompt cache is warm invalidates the cached prefix and often costs more than leaving it untouched until cache expiry.
2. **Tool/skill prompt bloat:** Every enabled MCP server and skill schema rides on every turn even when unused for the session.
3. **No dry-run measurement before enabling context transforms:** Turning on aggressive trimming or summarization without an `observe`-only baseline risks silent quality regressions or unmeasured net cost increases.

ContextGuru reports 15–35% end-to-end API cost reduction by prioritizing **prompt-cache preservation first** and **deterministic trimming second**, with an `observe` dry-run mode (zero mutation, zero extra model calls) and offline trace replay (`save-more`).

## Proposed Design

1. **Direct trial of `context-guru` in `observe` → `conservative` mode:**
   - Run `context-guru` in `observe` mode on a slice of Hermes / `hermes-pool-llm` traffic to measure actual cache-miss causes, duplicate/superseded tool output overhead, and unused-tool/skill token cost before changing any request bytes.
   - If baseline savings validate `>= 10%`, roll out `conservative` (deterministic-only: lossless repack, dedup, command filters, search folding — zero extra model calls).
2. **Native `pre_expiry` cache-aware compaction & `1-hour-on-wait` tiering in Hermes:**
   - Stage background compaction summaries without mutating the live prompt while the provider prompt cache is warm; swap the summary in only on a cold cache return or hard context-window ceiling.
   - Adopt `1-hour-on-wait` cache tiering for long-running sessions (`>= 150k` tokens) after the first cold rebuild instead of burning keep-alive pings.
3. **Unused-tool/skill cost attribution & history-driven deferral (`defer: auto`):**
   - Attribute per-tool/skill prefix token cost against actual invocation counts across sessions, and defer zero-use tools to names-only stubs loaded on demand via search.
4. **Placeholder-to-real credential injection (`static-inject` / `token-exchange-aiac` pattern):**
   - Extend `token-broker` / worker egress so sandboxed workers hold only placeholder tokens while the host-side proxy injects real scoped credentials on outbound requests.

## What Not to Take / Non-Goals

- Local TLS-MITM CA decryption (`cortex` laptop mode) for Hermes — Hermes owns its own LLM/tool client and `hermes-pool-llm` proxy directly.
- Adding a second production Kubernetes sidecar proxy alongside Aurora CP / `token-broker`.
- Unmeasured `xhigh`/`ultrahigh` model-in-the-loop context sweeps on autonomous worker traffic without an `observe` baseline and quality eval.

## Acceptance Criteria

- [ ] **Dry-run `observe` report:** Running `context-guru` in `observe` mode (or equivalent Hermes telemetry) over >= 24h of real Hermes/worker traffic produces a breakdown of cache-miss causes, redundant tool-output bytes, and unused-tool token spend with zero request mutations.
- [ ] **Warm-cache compaction guard:** Hermes compaction does not invalidate a warm prompt cache below the hard window ceiling; staged summaries apply cleanly on cold return or ceiling hit.
- [ ] **Deterministic trimming benchmark:** Enabling deterministic tool-output dedup/folding reduces input tokens by >= 10% on multi-turn worker traces with zero regression on task completion.
