---
status: idea
priority: high
issue: null
source: "NeurIPS 2026 AgenticOS Workshop (arXiv:2610.30151, arXiv:2608.28027, Cache-Aware Context Assembly, Source Severance)"
created: 2026-12-11
---

# MCP `server/discover`, Causal Schema Staging, Overlap-Gated Ordering & Source Severance

## Problem / Motivation

Four systems-layer bottlenecks identified at the NeurIPS 2026 AgenticOS Workshop apply directly to Hermes MCP startup, tool-schema footprint, prompt-cache assembly, and cross-host session resume:

1. **Legacy MCP SSE handshake & schema bloat (`arXiv:2610.30151` — *The Cost of Saying Hello*):** Legacy MCP SSE framing breaks HTTP/TCP connection pooling (**3 TCP connections, 3 wire RTs / 230 ms** at 50 ms RTT), whereas modern `server/discover` with era-pinning achieves **0 wire RTs** on warm reconnect and fails fast on version skew (`-32022`). Worse, MCP incurs **78 tokens per capability** (15,618 tokens for 200 tools vs. 24 tok/cap for A2A and 107 tok/cap for ACP).
2. **Eager schema disclosure hurts accuracy as well as tokens (`arXiv:2608.28027` — *String / SFMD*):** Exposing full tool/app details even one turn early drops accuracy by up to **23 pts**; causal staging behind minimal `/open` + `/act` verbs (constant 53-token resident surface) cuts wrong actions **28% → 2%** and episode tokens **-33.5%** (+1.3 pp success).
3. **Unconditional cache-aware memory reordering backfires (*Cache-Aware Context Assembly*):** Across 23,400 vLLM requests, prefix-preserving memory ordering cuts median TTFT **22.4%** at high turn-to-turn overlap, yields **~0 benefit below ~0.2 overlap**, and trades Exact Match monotonically (~8.5 ms saved per EM point lost).
4. **Silent origin tethering on cross-host resume (*An Agent Can Move and Still Not Be Portable*):** Resuming checkpoints across hosts (e.g., Mac `src=desktop` sessions moved to `hermes-hub`) leaves serialized local file paths, sockets, and handles covertly tethered to the origin machine unless migration obligations and source severance are enforced.

## Proposed Design

1. **Upgrade legacy SSE MCP clients to `server/discover` + era-pinning:**
   - In `tools/mcp/transport.py` and `tools/mcp/discovery.py`, prefer `server/discover` with pinned schema-era hashes on reconnect (0 wire RTs warm, explicit `-32022`-style fail-fast on era mismatch) and avoid legacy multi-connection SSE bring-up whenever Streamable HTTP / `server/discover` is supported.
2. **Causally stage and facet MCP tool schemas (`78 tok/tool` tax reduction):**
   - Extend `tools/mcp/schema.py`, `tools/mcp/schema_cache.py`, and `tools/deferral.py` so cold turns carry only compact server/capability facets; disclose full JSON parameter schemas lazily only after the model opens/selects the relevant tool family, keeping the resident `tools[]` prefix cache-stable across turns.
3. **Overlap-gated prefix-preserving memory ordering (`overlap > 0.2`):**
   - In `agent/memory_context.py` and turn prompt assembly, apply prefix-preserving memory ordering **only when turn-to-turn recalled-memory overlap exceeds `0.2`**, and disable TTFT-oriented reordering on precision-critical judge/verification calls where Exact Match must not regress.
4. **Explicit migration obligations & source-severance tests on cross-host resume:**
   - In `persistence/conversation/lineage.py` and `gateway/session_context.py`, attach explicit migration obligations to resumable session state (rebindable `cwd`/workspace root, MCP server handles, credential scopes) and fail/re-anchor cleanly when host bindings differ.
   - Add **source-severance tests** under `evals/` that replay restored sessions with origin host paths, sockets, and caches completely severed.

## What Not to Take / Non-Goals

- Do **not** mutate `tools[]` or system prompts mid-turn in ways that bust per-conversation prompt caches (keep `server/discover` facets stable at session/compression boundaries).
- Do **not** reorder evidence for TTFT savings on verifier/judge or high-precision passes.
- Do **not** replace `git worktree` isolation with custom CoW blob stores (NeurIPS 2026 AgenticOS #21 negative result below 83.6% convergence).

## Acceptance Criteria

- [ ] MCP HTTP transport uses `server/discover` + era-pinning on supported servers, achieving 0-RT warm reconnects and clean version-mismatch errors.
- [ ] Staged/faceted MCP discovery lowers per-turn prompt footprint below the 78 tok/tool eager baseline while preserving prompt-cache hit rates and reducing wrong-tool calls.
- [ ] Prefix-preserving memory ordering is gated on turn-to-turn overlap `> 0.2` and bypassed on precision-critical judge/verification calls.
- [ ] Cross-host session resume validates migration obligations explicitly and passes source-severance replay tests in `evals/` with origin handles unavailable.
