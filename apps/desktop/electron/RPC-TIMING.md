DesktopRPC throughput timing

Required invariant: existing hermes_desktop_http_request_duration_seconds samples,
route normalization, alert thresholds and request scheduling do not change.
Diagnostics are best effort and never change a request result or error.

The additional hermes_desktop_throughput_phase_duration_seconds histogram has
only five possible phase labels (no URLs, client, connection, session or request
IDs). Only throughput requests emit it. Each renderer buffers at most 100 phase
events; delivery follows the established RPC batch in a separate request so an
older backend rejecting rpc_phase cannot discard existing alert samples.

Phase boundaries:
  ipc_roundtrip: existing preload invocation to settlement, including IPC queueing,
    routing/dial, admission, transport and response decoding. NOT pure IPC overhead.
  admission: entry into the SSH gate until the request receives an available slot.
  ssh_transport: HTTP request start through complete response body, over an SSH
    tunnel. Includes socket admission, backend execution and network/body transfer;
    it does not isolate SSH protocol time or bulk tunnel establishment.
  http_transport: same boundary on non-SSH HTTP connections.
  response_decode: body concatenation/decompression/JSON parsing, including errors.

Phases are independent histograms, not correlated traces. Do not subtract p95s
or sum these into an end-to-end latency: IPC roundtrip contains the other phases,
and retries/fan-out may produce multiple transport/decode observations. Routing,
dial and renderer IPC overhead remain in the roundtrip but are not separately
attributed. Historical samples cannot be retrospectively attributed.

Suggested mechanism for a controlled check:
  Run the colocated api-transport and ssh-request-priority Vitest suites. They use
  a delayed loopback response and a deliberately queued read to verify the real
  boundaries and request context across another request draining the queue.
  Run rpc-phases.node-test.mjs and src/lib/rum.node-test.mjs with node --test;
  run just test tests/hermes_cli/test_rum_metrics.py for closed cardinality,
  cumulative histogram output, atomic rejection and unchanged RPC samples.

Live verification requires a Desktop and backend containing this revision.
Do not inject production metrics, change alert rules or restart an active Desktop
just to claim diagnostic deployment. Read the loaded vmalert rule and VM ALERTS
on the monitoring host; recovery without traffic is not proof of healthy latency,
and natural recovery alone is not proof of a root-cause repair.
