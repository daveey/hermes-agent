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
