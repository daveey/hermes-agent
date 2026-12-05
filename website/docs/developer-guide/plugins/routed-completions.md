---
sidebar_label: Routed completions
title: Replayable routed producer completions
---

# Routed producer completions

A trusted host-side plugin can return a background result to a conversation the
gateway already owns. This uses the existing gateway admission FIFO and receipt,
not viewer input, a new execution ledger, or an inline completion consumer.

```python
from pathlib import Path
from hermes_cli.plugin_completions import (
    RoutedCompletionReceipt, RoutedCompletionRefusal,
    admit_routed_completion, read_routed_completion,
)

# Run on a worker thread, never an asyncio event-loop thread.
receipt = admit_routed_completion(
    home=Path(owning_profile_home), session_id=owning_session_id,
    producer_id=stable_job_identity, text=immutable_result, timeout=20.0,
)
observed = read_routed_completion(
    home=Path(owning_profile_home), session_id=owning_session_id,
    producer_id=stable_job_identity, text=immutable_result,
)
```

Both functions are synchronous. `home` must be an absolute Path naming the actual
owning profile. Session and producer IDs are nonempty strings; text is nonblank;
none may contain NUL. Persist the producer identity and text in the producer's
outbox before calling. Do not generate a new identity on retry. The exact text is
compared on readback and conflicting payloads refuse. Local creation receipts and
compression-root aliases remain visible after route changes.

The frozen `RoutedCompletionReceipt` has `status` (`admitted` or `missing`),
`session_id` (the FIFO's ledger owner), and `admission_id` (None only for missing).
An admitted receipt proves durable admission, not model execution or outbound
delivery. `read_routed_completion` additionally returns None when a qualified
read of this profile proves this producer has no committed admission. `missing`
means the addressed session is absent after an actual profile-store read. Store,
transport, capability and owner failures never become None or missing.

`RoutedCompletionRefusal.reason` is a bounded code, with `kind` either `transient`
(retry unchanged input) or `blocked` (route, authorization, capability or payload
needs attention). `capability_unsupported` is blocked; store/configuration outages
are transient. The owner-loop boundary contains typed configuration outages
before their `SystemExit` can stop asyncio. Refusals never embed connector credentials or raw store errors.
An `admission_timeout` or `admission_cancelled` is uncertain: admission might have
committed. Read/retry only the same identity and payload. A timeout does not cancel
the pending admission. Cancellation of an observer likewise does not release
replay serialization before the underlying write settles. The owner serializes
read/admit/read by the stable creation owner, not the mutable route principal,
so a concurrent native-to-detached retry still creates only one admission.
Existing committed receipts can be read or replayed without
a live gateway, even after the original route moved or disconnected.

For fresh admission the current process must have the live owning gateway. There
is no separate readiness boolean: a reconciler may start unconditionally, read its
outbox through `read_routed_completion`, and attempt admission for pending rows.
Retain unchanged pending rows on transient `gateway_unavailable` or
`profile_owner_unavailable`; do not inspect private published gateway/TUI state.
A successful readiness observation would race admission anyway. No public call
starts a gateway or adopts a session to make it ready.

The core selects its exact profile authority, restores a cold local creation receipt,
and resolves local, native or already-detached conversations. Native admission
borrows the committed connector provenance and rechecks current connector,
profile routing and sender authorization (never adapter-delegated grants). A
route naming another conversation refuses instead of delivering to that new
conversation; an already-detached conversation uses its own local delivery route.
API-server and unadopted inline history are not adopted by this API.

No runner, authority, registry, backend holder or SQL executor is public here.
Plugins import only the four names shown above, not the whole module or its
private helpers. `PluginContext.inject_message` remains a distinct, nonreceipted
scheduling interface. Explicit typed inline completion admission and
`InlineCompletionConsumer` remain separate and unchanged.
