# Finite gateway subscription class compatibility

The gateway's launch-policy route preserves `class:fast`, `class:standard`, or
`class:deep` until the executing turn has its durable session ID. It does not
resolve `auto` credentials for a literal class marker. After session and one-turn
model precedence, `agent/class_routing/gateway.py` resolves the selected class
against that session's configuration before constructing a provider client.

The implementation ports the existing policy validation/capability filters and
transactional sticky provider-weighted allocator, not the former Kanban or session
persistence implementation. Its only local store is the existing dedicated
`model-routing.sqlite3` allocation ledger (no credentials or prompts). Native
OAuth-only pools preserve all credential rows for persistence while restricting
selection and rotation. Prepare failures roll back allocation/counters.

Compatibility is subscription-only even if a registry contains metered entries.
Disabled routing, unsupported classes, non-auto class providers, ineligible routes,
exhausted OAuth pools, ambiguous managed concrete pins and mismatched native
transports fail closed. There is no paid fallback chain. Anthropic refresh stays
inside the selected native OAuth pool. Request assembly, middleware-to-send and
request-client checkout revalidate the runtime tuple and credential. A literal
class marker is refused at the common outbound boundary even on entry paths that
do not yet implement allocation.

The final native HTTP transport also checks the serialized JSON model and the
case-insensitive effective authentication headers after SDK body/header overlays,
custom/default headers and request hooks. A foreign bearer or any paid API-key
header is refused before peer dispatch. The fence covers proxy mounts, redirected
requests, cached clients, SDK `with_options()` and native Responses as well as
Anthropic streaming/nonstreaming sends. Canonical HTTPS scheme, effective port and
native path are required during initial allocation, refresh, rotation and the
actual send; hostname equality alone is insufficient. SDK-wrapped policy refusals
terminate without network retry, credential rotation or fallback.

Scope: gateway-owned launch-policy sessions, including finite CLI reviewers. This
is not restoration of the monolith's entire model-switch, auxiliary, Kanban, or
Aurora-persistence stack. External worker-daemon pre-resolution is unchanged.
Managed-worker construction retains its prior independent route resolution; it
does not silently allocate from a readiness probe.

The CLI usage file comes from the committed terminal receipt. `model` and
`provider` describe the actual selected runtime, and `session_id` is the terminal
stream-json session ID. `requested_model` and `served_model` are passed through
from the agent result; an unobserved served model is null, never inferred from
configuration or the selected model.

Tests:

    scripts/run_tests.sh tests/gateway/test_subscription_class_routing.py tests/gateway/test_subscription_class_oneshot.py tests/agent/test_subscription_wire_fence.py

The composed test runs the real CLI, gateway, native Anthropic SDK and durable
receipt path with an HTTP-only fixture. It never replaces `run_conversation` or
constructs a success receipt. Production acceptance additionally requires the
original finite invocation, its own-session provider log and canonical consumer
recovery after reviewed deployment by the rollout owner.
