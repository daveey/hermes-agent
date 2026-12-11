# Gateway & Agent `class:*` Routing via `hermes-llm` (`pool-llm`)

`hermes-llm` (`http://127.0.0.1:8765` on `hermes-hub`, `http://100.104.201.88:8765`
over Tailscale) handles all `class:fast`, `class:standard`, `class:deep`, and `auto`
tier selection, account headroom scoring, sticky session affinity, interactive
reserve, metered spend caps, and single-flight OAuth token refresh centrally in
Aurora Postgres (`hermes_llm`).

The former in-process `agent/class_routing/` distributed SQLite/CP allocator and
SDK transport wire fence have been retired in favor of thin routing helpers in
`agent/pool_llm_route.py` (`re-exported` via `hermes_cli/pool_llm_route.py`).

## Resolution Rules (`agent/pool_llm_route.py`)

For homes with `model_routing.enforce_subscription_only: true`, the managed
policy takes precedence over every rule below: routing must be enabled, the
model must be `auto` or `class:fast|standard|deep`, and execution must use the
configured central router (or its default local endpoint). Concrete pins, paid
classes, bypass and custom endpoint overrides are refused before credential
resolution. Init, model switches, auxiliary work and delegated children share
that guard. Final request assembly fences middleware/fallback changes too.
Unmanaged clients retain the explicit-provider/custom endpoint behavior below.

The serving `hermes-llm` must implement subscription-only automatic classes
(native provider, OAuth auth and subscription billing at candidate selection,
including retries/exhaustion). Agent-side routing alone does not establish the
router's account policy. Deploy that central policy before enabling this path;
do not treat source recognition in a fleet audit as live billing proof.

1. **Class Selectors (`is_class_selector`)**:
   - `auto` and `class:*` (`class:fast`, `class:standard`, `class:deep`) pass straight
     through to `AIAgent(model=..., provider="pool-llm")` (and auxiliary/compression
     clients) on the Anthropic `/v1/messages` wire so `hermes-llm` resolves the tier
     per turn.
2. **Transparent `HERMES_LLM_URL` Routing**:
   - When `HERMES_LLM_URL` (or `HERMES_LLM_BASE_URL` / `HERMES_POOL_LLM_URL` /
     `HERMES_POOL_LLM_BASE_URL`) is set in the environment and `HERMES_LLM_BYPASS != "1"`,
     inference execution routes through `pool-llm` even when a caller or legacy worker
     specifies `--provider openai-codex`, `--provider anthropic`, `--provider gemini`,
     `--provider openrouter`, or `--provider auto`.
   - Explicit custom `--base-url` overrides aimed at non-`hermes-llm` endpoints (such
     as local mock test servers) remain untouched.
3. **Wire Selection & Attribution Headers**:
   - `claude*` / `anthropic/*` / `class:*` / `auto` -> `anthropic_messages` (`<root>/v1/messages`)
   - `gpt-*` / `o1*` / `o3*` / `o4*` / `codex*` / `grok*` -> `codex_responses` (`<root>/v1/responses`)
   - `gemini*` / `google/*` / `openrouter/*` / other -> `chat_completions` (`<root>/v1/chat/completions`)
   - Non-empty `X-Hermes-{Workload,Lane,Session-Id,Card-Id,Run-Id,Host}` attribution
     headers are attached automatically without overriding explicit caller headers.

## Tests

    scripts/run_tests.sh tests/agent/test_pool_llm_route.py tests/hermes_cli/test_pool_llm_v2_route.py
