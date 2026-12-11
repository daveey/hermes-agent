---
title: Private HTTP request tracing
---

Request tracing is disabled by default. An operator can explicitly enable the local backend with `hermes config set dashboard.request_tracing.enabled true`. The optional `dashboard.request_tracing.endpoint` defaults to `http://127.0.0.1:10428/insert/opentelemetry/v1/traces`; only credential-free HTTP loopback endpoints are accepted. Restart through the backend's supported updater to load changes. It applies to the server process, not individual chat profiles. No public collector is contacted.

The backend propagates validated W3C traceparent to Aurora CP. Requests taking more than one second or returning 5xx are selected, with a deterministic one-percent baseline. Completion includes streaming response bodies. Export runs on a daemon thread with a two-second timeout and a 64-request queue; overload drops telemetry, never application requests. Shutdown closes admission without waiting on network I/O. Each server lifespan gets a fresh exporter.

Span names use the existing closed normalized route vocabulary, never raw URLs, plugin names, session IDs, bodies or SQL text. Per-service threshold selection does not guarantee a downstream fast service exports its span when only the upstream service is slow. VictoriaTraces lineage acceptance must inspect actual parent/span IDs, not merely an ingestion counter.
