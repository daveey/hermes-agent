# Ideas & Improvement Candidates (`docs/ideas/`)

This directory holds **1-page improvement candidates and experiment records** for `softmax-universe/daveey-hermes`, following the `repoptimizer` v2 `docs/ideas/` convention.

## Frontmatter Schema

```yaml
---
status: idea        # idea | ready | in-progress | passed | weak-evidence | rejected | shipped
priority: medium    # high | medium | low
issue: null         # GitHub issue number in softmax-universe/daveey-hermes
source: manual      # Repo, PR, benchmark, or incident that inspired this
created: 2026-12-08
---
```

## Current Ideas

| Idea | Status | Priority | Issue | Source Inspiration |
| --- | --- | --- | --- | --- |
| [Guarded Tool-Call Chains (`run_guarded_chain`) & Trace Replay Tags](guarded-tool-chains-and-compiled-skills.md) | `passed` | high | — | `chengwu2020/HarnessMM`, `kevinb6e/pi-harnessmm` |
| [Hermes Client & `always-on-backend` Performance Audit & Ideas (2026-12-09)](2026-12-09-hermes-client-backend-perf.md) | `passed` | high | — | `2026-12-09 client/backend performance investigation` |
| [ContextGuru `observe`/`conservative` proxy evaluation, `pre_expiry` cache-aware compaction, and Cortex placeholder-credential injection](context-guru-cortex-observe-and-cache-compaction.md) | `idea` | high | — | [`rossoctl/context-guru`](https://github.com/rossoctl/context-guru) & [`rossoctl/cortex`](https://github.com/rossoctl/cortex) |
| [Type-Aware Working-Memory Quarantine, Provenance Guards & DolphinBench Evals](2026-12-11-working-memory-quarantine-and-dolphinbench-evals.md) | `idea` | high | — | `NeurIPS 2026 AgenticOS Workshop` |
| [MCP `server/discover`, Causal Schema Staging, Overlap-Gated Ordering & Source Severance](2026-12-11-mcp-discovery-staging-and-source-severance.md) | `idea` | high | — | `NeurIPS 2026 AgenticOS Workshop` |
