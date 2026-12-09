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
