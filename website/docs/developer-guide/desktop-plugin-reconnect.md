# Plugin gateway reconnect requests

Desktop plugins can opt a replay-safe RPC into bounded recovery from a gateway
restart. Existing calls remain fail-fast; the host does not replay them by default.

```ts
const controller = new AbortController()
const options = {
  waitForReconnect: true,
  retryBudgetMs: 60_000,
  signal: controller.signal
}

// Ambient socket: explicitly name the BACKEND owner, not just a Desktop alias.
await host.request('session.resume', { session_id, profile: 'worker' }, undefined, options)
await host.request('prompt.submit', { session_id, profile: 'worker', text }, undefined, options)

// Registry source: use a descriptor from host.profileRoutes(). The host pins
// params.profile to route.targetProfile; a conflicting profile is rejected.
await host.requestProfile(route, 'prompt.submit', { session_id, text }, undefined, options)
```

The fourth argument of `request`, or fifth argument of `requestProfile`, accepts:

- `waitForReconnect`: opt in to replay of known transport-disconnect and protocol
  readiness failures, including the profile pool's reconnect cooldown.
- `retryBudgetMs`: positive finite total budget for the entire operation, including
  dialing, RPC attempts and backoff. Default: 60 seconds. The existing positional
  `timeoutMs` bounds each RPC attempt, capped by the remaining total budget.
- `signal`: cancel waiting and prevent further attempts. Also works without
  `waitForReconnect`. Cancellation cannot retract a prompt already admitted by
  the backend; a caller timeout likewise does not prove that nothing happened.

Only explicitly recognized transport/readiness failures are retried, including
classified pre-open WebSocket failures, dial timeouts and restart/unavailable
handshake closes. RPC errors, observable authentication/HTTP 4xx errors, logical
refusals, ordinary RPC timeouts and route changes fail immediately. Display text
alone never authorizes replay of a dial failure. Browser WebSocket hides HTTP
handshake status: an opaque pre-open error cannot distinguish an unavailable
endpoint from an HTTP refusal, and is retried only within the same bounded budget.
Adapters that expose the status preserve 4xx refusals as terminal (only 502/503/504
HTTP handshake failures are retryable). Explicit auth/policy close codes are also
terminal. The gateway's normal connection owner performs redial; this helper does
not start another reconnect controller.

For `prompt.submit`, the host creates one `submission_id` before the first attempt
and reuses it on every retry, including after a lost ACK. A supplied `submission_id`
or `input_id` is retained. Independent calls are separate submissions: if your
plugin also retries outside the host call, pass its own stable identity. The
backend must support identified prompt admission for duplicate protection.
For other methods, enable retries only when the method is replay-safe.

Ambient retries require an explicit nonempty `params.profile` and stop if the
foreground connection/profile changes. Descriptor retries revalidate the registry
before replay and stop if the route is removed, retargeted or cannot be verified.
The legacy string overload retains its sole-local/legacy topology restriction.

This is an additive options API; older Desktop hosts can ignore extra arguments
and still fail fast. Do not assume reconnect protection on an older build.
