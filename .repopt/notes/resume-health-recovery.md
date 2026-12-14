# Resume incident health probes

Required invariant: resume recovery may skip its retry countdown only after an observed probe failure followed by a successful owner-scoped persisted read. A healthy HTTP endpoint alone is not storage readiness. Stopping the watcher suppresses later callbacks and scheduling; probes never overlap.

Mechanism: watchResumeHealth reads one latest persisted message page (limit=1) via hermesApiAs with the session owner captured at watcher creation. This replaces two sequential requests. Each read permits 5000ms for remote SSH RTT and moderate backend load. Consecutive failures schedule the next read after 1000, 2000, 4000, then at most 8000ms, measured from settlement rather than request start. Healthy reads before any failure keep the 1000ms cadence without declaring recovery; the first post-failure success signals recovery and ends polling.

Validation: resume-outage-recovery.test.tsx passes all 24 cases. Two new regressions fail on the base implementation: a 3s simulated remote read is prematurely timed out/retried, and repeated failures continue polling every second. The tests cover no overlapping slow reads, URL encoding, bounded exponential delays, the failure latch, one-shot recovery and stop during an in-flight read. Targeted ESLint and renderer tsc pass (Node 26; tsc requires a larger heap and installed bootstrap-installer dependencies). Exact-head PR CI remains the landing gate.

Scope: this qualifies renderer watcher scheduling and request options, not measured live SSH latency or deployment of the Desktop application.
