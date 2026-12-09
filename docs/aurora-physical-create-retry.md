# Aurora physical session creation retries

Required invariant: one logical create keeps the original physical session,
original records and projection, with the same owner/epoch fences. It never
replays a prompt or allocates a replacement session to recover a lost reply.

Gateway binding creation already derives its canonical session ID from the
profile, authenticated principal and request_id. Native Kanban creation uses
its board/card/run request identity. CPBindings persists the frozen receipt
before materializing that exact session. Neither a TUI draft's in-memory key
nor root POST /v1/sessions is the physical creation protocol.

Recovery mechanism: the binding materializer and public physical sessions.create
share a bounded CREATE/KEEP PUT helper. On a no-status transport loss or a
response-read timeout it repeats the identical PUT once, including the same
session ID, physical owner, epoch and body. CP rechecks authority and returns
an existing original session without updating its cells, counters or revision.
No new epoch is observed during this retry. A repeated timeout escapes to the
caller; an HTTP refusal, malformed JSON/acknowledgement, or closed store is not
retry permission. The legacy nonphysical adapter remains single-attempt.

This is not permission to retry graph writes, admissions, prompt submission or
an entire gateway operation. CLI gateway timeout reconciliation stays resume-only;
unreconciled unknown execution remains fail-closed if reconciliation also fails.

Regression coverage: test_binding_sessions_physical.py exercises committed and
uncommitted lost PUT replies through public reservation, identical frozen
requests, one graph publication, refusal/ACK controls, and a real loopback HTTP
response-body timeout. test_physical_materialization_usage.py covers the public
physical create entry point and a single epoch observation. The existing CP
physical original materialization suite separately verifies CREATE/KEEP leaves
the complete PostgreSQL session and authority cut unchanged on repeat.
