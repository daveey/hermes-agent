---
status: passed
critic_verdict: pass
critic_reason: "Pass on the omnibus build: histogram and display caching already exist; residual polling and slot causality need current attribution. Re-scope Desktop timing separately."
priority: high
source: 2026-12-09 client/backend performance investigation
created: 2026-12-09
routed_at: "2026-12-09T19:15:42+00:00"
---

# Hermes Client & `always-on-backend` Performance Audit & Ideas (2026-12-09)

## Live Findings (Measured on `hermes-hub` & `David-MBP`)

During the 2026-12-09 session-switching slowdown investigation, after clearing the Aurora Control Plane `FOR NO KEY UPDATE` lock convoy (CP `#551`) and lock-free coordination reads (CP `#537`), the remaining client/backend performance and observability bottlenecks were measured:

1. **`GET /v1/cards/{card_id}` 37 req/s N+1 polling storm**
   - In a 5-minute steady-state window on `hermes-hub`, `GET /v1/cards/{card_id}` accounted for **37.0 req/s** (**1.58 concurrent handler-s/s**, #2 overall time sink on CP after `transcript/edit/replace`).
   - Callers across `hermes_cli/aurora_kanban.py`, workers, and hub daemons repeatedly fetch individual cards rather than using batch endpoints, cursor-gated delta reads, or short-TTL ETag caches.
2. **End-to-end Desktop session-switch latency (~170–530 ms net over SSH)**
   - Post-`#551`, direct CP session reads take **11–15 ms**, while end-to-end `Hermes.app` → Electron IPC → SSH tunnel → `always-on-proxy` → `always-on-backend` → CP calls take **~170 ms** (`/api/sessions/{id}`), **~430 ms** (`/messages?limit=50`), and **~530 ms** (`/timeline?limit=50`).
   - Neither `always-on-backend` nor Hermes Desktop exports client-perceived session-switch or `/api/sessions/*` route latency histograms to VictoriaMetrics, leaving regressions invisible until users feel lag.
3. **Dual-slot `always-on-backend` CPU & memory contention on `hermes-hub`**
   - During rollovers, a draining slot (e.g. `:9150` at **55% CPU / 1.89 GB RSS**) can remain alive for 20+ minutes hosting long-running delegated subagent trees alongside the active slot (`:9148` at **31% CPU / 926 MB RSS**), competing for hub CPU and memory.
   - `desktop.log` also showed repeated `400: Chat is not owned by this runtime; reconnect and retry` on `GET /api/plugins/account-usage/selection?session_id=...` during slot transitions.

## Proposed Work Items

### 1. Eliminate the 37 req/s `GET /v1/cards/{card_id}` N+1 polling storm
- Audit top callers of `GET /v1/cards/{card_id}` in `hermes_cli/aurora_kanban.py` and hub daemons (`hermes-worker-daemon`, `hermes-telemetry-bridge`, `plugins/kanban`).
- Coalesce per-card reads into batch list/summary queries (`GET /v1/cards?view=summary` or cursor-gated `state_version` caching with `If-None-Match` ETag support) and drop redundant polls when `/v1/state/cursor` has not advanced.
- Target: reduce `GET /v1/cards/{card_id}` from **37 req/s** to **<5 req/s**, bringing total CP RPS under the 60 req/s `AuroraCPRequestStorm` alert floor.

### 2. Instrument `always-on-backend` & Desktop session-switch latency
- Expose normalized per-route HTTP duration histograms (`hermes_backend_http_request_duration_seconds`) on `always-on-backend` (covering `/api/sessions/{id}`, `/timeline`, `/messages`, `/api/plugins/*`) for VictoriaMetrics scraping.
- Record a lightweight client-side `session_switch` timing span (click → first rendered timeline frame) in Hermes Desktop so SSH/IPC/React regressions show up alongside CP latency in Grafana (`hermes-latency`).

### 3. Reduce draining-slot `always-on-backend` overlap
- Ensure long-lived delegated subagent fan-outs either checkpoint cleanly or run isolated from interactive UI slots so draining backends do not pin 50%+ CPU alongside the active UI backend.

## Critic disposition (2026-12-09)

Pass on building this omnibus proposal as written; split and re-evidence the
residual work. The measurements above are historical incident claims, not
measurements reproduced by this critic pass. Evidence below is source inspection
at audited main `b52352f228`, not proof of deployment or scrape health.

1. Backend histogram: already implemented. The exact proposed metric name is
   defined in `hermes_cli/observability/http_metrics.py:12`; bounded route labels
   are at `:17-30` and final-body/cancellation observation at `:75-102`.
   `hermes_cli/web_routers/http_metrics.py:10-13` exposes authenticated pull
   metrics. Check deployment and scraping before proposing replacement code.
2. Card read caching: already implemented for display callers.
   `hermes_cli/aurora_kanban.py:676-731` separates fresh authority reads from
   single-flight/TTL/stamp-detail display caching. Conditional ETag reuse is at
   `:448-494`; shared panel listing and dependency hydration are in
   `hermes_cli/aurora_kanban_panel.py:1027-1160`. A current caller-attributed
   residual request baseline is needed before selecting an optimization.
3. Desktop switch-to-visible-transcript duration is the highest-ranked residual
   investigation. `apps/desktop/src/store/desktop-metrics.ts:1094-1120` measures
   flow completion/cancellation, not latency. Selection fencing and warm-cache
   publication live in `apps/desktop/src/app/session/hooks/use-session-actions/index.ts:1150-1208,1431-1458`.
   This is a recommendation for a separate narrow proposal, not build approval.
4. Draining-slot changes are deferred. Ownership protection exists in
   `hermes_cli/active_sessions.py:229-297,753-783`. The actual roller and external
   daemon writer paths, live handles and causal load contribution have not been
   verified here. No process exclusion, forced drain or new fencing prerequisite
   is proposed by this pass.

### Required invariants for a narrowed follow-up

- Fresh CAS/fence/read-modify-write semantics must remain fresh. In particular,
  `_patch_requirements` at `hermes_cli/aurora_kanban.py:1314-1325` reads current
  version state; never apply a global display TTL to authority reads.
- Any new switch timing ends at a visibly committed selected transcript or
  legitimate empty state, not a sidebar highlight, loader or completed REST call.
  Superseded selections cannot complete the new selection's timing.
- Preserve telemetry opt-in, bounded labels, profile/backend isolation, child
  completion and single-writer ownership. Do not emit session IDs or content.

### Suggested mechanism and acceptance

First verify existing deployed backend metrics and current Desktop timing owners.
Reuse the current opt-in metrics path for a bounded foreground-selection timing
span if the gap is confirmed. Test warm/cold selection, rapid A-to-B-to-C,
reconnect, failure, empty transcripts and profile/backend changes. Publish a
reproducible before/after measurement under a named workload; instrumentation
alone is not a latency improvement. Do not add a blanket cache or target global
<5 request/s on the strength of the old aggregate number.

This pass does not authorize a builder or claim a live benchmark, runtime rollout,
VictoriaMetrics scrape, or duplicate-card census.
