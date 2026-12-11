# Typed relational session state

Legacy-origin reconciliation and retained-origin restore adapters have been retired.
They must not republish archived cell-backed authority into a live session.

Aurora session bindings use `/v1/state/bindings` and per-session
`/v1/state/session-receipts`. Frozen launch configurations use owner-scoped,
content-addressed `/v1/state/session-configs`. Resumable subagent records use
`/v1/state/subagents`; writes compare the entire observed metadata and status,
including the state, process owner stamp and automatic resume attempt count.
The server rejects stale observations with HTTP 409. New records use `create_only`.
A transport failure or malformed acknowledgement does not authorize write replay.

The physical-owner environment override is no longer a reader selector. Sessions,
transcripts and runtime epochs use the typed relational APIs for all homes.
