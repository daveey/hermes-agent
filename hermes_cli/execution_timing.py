"""Bounded, low-overhead execution timing histograms across Hermes gateway surfaces. [daveey]

Covers five independent surfaces without ever retaining raw paths, queries,
arguments, prompts, or credentials:

* ``http`` -- FastAPI HTTP routes (expanded allowlist; normalized templates only).
* ``rpc`` -- WebSocket / TUI JSON-RPC methods (handler wall/CPU + lane queue wait).
* ``turn_stages`` -- Agent turn lifecycle (prepare, system prompt, LLM middleware,
  LLM API call, LLM TTFT, tool batches, per-tool execution, absorb/complete/post-turn).
* ``api_server`` -- Gateway OpenAI-compatible & platform HTTP API routes (aiohttp).
* ``control`` -- Gateway Unix control-socket verbs (queue wait + handler run + total).

Every category keeps at most ``MAX_KEYS_PER_CATEGORY`` named keys plus ``other``.
Snapshots are exported inside ``loop_accounting.snapshot()["execution_timings"]``.
"""
from __future__ import annotations

from bisect import bisect_left
import collections
from contextlib import contextmanager
import os
import re
import threading
import time
from typing import Any, Iterator, Optional

OTHER = "other"
CATEGORIES: tuple[str, ...] = ("http", "rpc", "turn_stages", "api_server", "control")
MAX_KEYS_PER_CATEGORY = 128
MAX_SLOW_SAMPLES = 128
DEFAULT_SLOW_THRESHOLD_MS = 250.0

# 15 upper bounds in ms + 1 "+Inf" overflow bucket = 16 integer buckets.
LATENCY_BOUNDS_MS: tuple[int, ...] = (
    1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000,
)
_BOUNDS_NS: tuple[int, ...] = tuple(ms * 1_000_000 for ms in LATENCY_BOUNDS_MS)
_NUM_BUCKETS = len(LATENCY_BOUNDS_MS) + 1
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,96}$")

# Expanded literal-template allowlist for gateway FastAPI + aiohttp api_server routes.
# Single-segment ``{name}`` placeholders only; never raw IDs or query strings.
HTTP_ROUTE_TEMPLATES: tuple[tuple[str, str], ...] = (
    # Health / status / diagnostics
    ("GET", "/api/health"),
    ("GET", "/api/health/idle"),
    ("POST", "/api/health/retirement"),
    ("GET", "/api/status"),
    ("GET", "/api/shared-metrics/consent"),
    ("PUT", "/api/shared-metrics/consent"),
    # Sessions
    ("GET", "/api/sessions"),
    ("GET", "/api/sessions/search"),
    ("GET", "/api/sessions/stats"),
    ("GET", "/api/sessions/empty/count"),
    ("POST", "/api/sessions/import"),
    ("POST", "/api/sessions/prune"),
    ("POST", "/api/sessions/bulk-delete"),
    ("GET", "/api/sessions/{session_id}"),
    ("PATCH", "/api/sessions/{session_id}"),
    ("DELETE", "/api/sessions/{session_id}"),
    ("GET", "/api/sessions/{session_id}/messages"),
    ("GET", "/api/sessions/{session_id}/timeline"),
    ("GET", "/api/sessions/{session_id}/messages/around"),
    ("GET", "/api/sessions/{session_id}/mutation-snapshot"),
    ("GET", "/api/sessions/{session_id}/latest-descendant"),
    ("GET", "/api/sessions/{session_id}/outcome"),
    ("GET", "/api/sessions/{session_id}/export"),
    ("GET", "/api/session-kanban-tasks"),
    # SessionState v2
    ("GET", "/api/session-state"),
    ("GET", "/api/session-state/{session_id}"),
    ("POST", "/api/session-state/actions"),
    # Profiles
    ("GET", "/api/profiles"),
    ("POST", "/api/profiles"),
    ("GET", "/api/profiles/sessions"),
    ("GET", "/api/profiles/sessions/stamps"),
    ("GET", "/api/profiles/projects/tree"),
    # Cron / models / tools / skills / config / auth
    ("GET", "/api/cron/jobs"),
    ("POST", "/api/cron/jobs"),
    ("GET", "/api/cron/jobs/{job_id}"),
    ("GET", "/api/cron/jobs/{job_id}/runs"),
    ("GET", "/api/model/info"),
    ("GET", "/api/model/options"),
    ("GET", "/api/models"),
    ("GET", "/api/tools"),
    ("GET", "/api/skills"),
    ("GET", "/api/config"),
    ("PUT", "/api/config"),
    ("GET", "/api/mcp/servers"),
    ("GET", "/api/ui-preferences"),
    ("PATCH", "/api/ui-preferences"),
    ("GET", "/api/auth/me"),
    ("GET", "/api/auth/providers"),
    ("POST", "/api/chat/file-upload"),
    ("GET", "/api/analytics/summary"),
    ("GET", "/api/ops/status"),
    ("GET", "/api/git/status"),
    ("GET", "/api/files/list"),
    ("GET", "/api/messaging/channels"),
    ("GET", "/api/delegation/status"),
    ("GET", "/api/actions/pending"),
    # Core & mods plugins
    ("GET", "/api/plugins/kanban/board"),
    ("GET", "/api/plugins/kanban/boards"),
    ("GET", "/api/plugins/kanban/session-labels"),
    ("POST", "/api/plugins/kanban/tasks"),
    ("PATCH", "/api/plugins/kanban/tasks/{task_id}"),
    ("GET", "/api/plugins/user-steps/session-cards"),
    ("GET", "/api/plugins/user-steps/requests"),
    ("POST", "/api/plugins/user-steps/respond"),
    ("GET", "/api/plugins/hub-sync/status"),
    ("GET", "/api/plugins/hub-sync/sessions"),
    ("GET", "/api/plugins/hub-sync/inbox"),
    ("GET", "/api/plugins/hub-sync/tasks"),
    ("GET", "/api/plugins/session-mentions/outbox"),
    ("POST", "/api/plugins/session-mentions/result"),
    ("GET", "/api/plugins/session-panel/changes"),
    ("GET", "/api/plugins/session-panel/snapshot"),
    ("GET", "/api/plugins/session-panel/cards"),
    ("GET", "/api/plugins/runners/v1/fleet"),
    ("GET", "/api/plugins/throughput/v1/series"),
    ("GET", "/api/plugins/hermes-monitor/workers"),
    ("GET", "/api/plugins/inbox/items"),
    ("GET", "/api/plugins/core-update/status"),
    ("GET", "/api/plugins/core-update/version"),
    ("GET", "/api/plugins/account-usage/last"),
    ("GET", "/api/plugins/account-usage/selection"),
    ("GET", "/api/plugins/latency/v1/ledger"),
    ("GET", "/api/plugins/latency/v1/gateway"),
    ("GET", "/api/plugins/latency/v1/series"),
    ("POST", "/api/plugins/latency/v1/spans"),
    ("POST", "/api/plugins/latency/v1/otlp/traces"),
    ("GET", "/api/plugins/latency/v1/metrics"),
    ("GET", "/api/plugins/lanes/v1/snapshot"),
    ("GET", "/api/plugins/blocked-panel/items"),
    ("GET", "/api/plugins/compute-rentals/status"),
    # Gateway OpenAI-compatible & platform api_server routes
    ("GET", "/health"),
    ("GET", "/health/detailed"),
    ("GET", "/v1/models"),
    ("GET", "/v1/models/options"),
    ("GET", "/v1/capabilities"),
    ("GET", "/v1/skills"),
    ("GET", "/v1/toolsets"),
    ("POST", "/v1/chat/completions"),
    ("POST", "/v1/responses"),
    ("POST", "/v1/runs"),
    ("GET", "/v1/runs/{run_id}"),
    ("GET", "/v1/sessions"),
    ("POST", "/v1/sessions"),
    ("GET", "/v1/sessions/{session_id}"),
    ("PATCH", "/v1/sessions/{session_id}"),
    ("DELETE", "/v1/sessions/{session_id}"),
    ("GET", "/v1/sessions/{session_id}/messages"),
    ("POST", "/v1/sessions/{session_id}/chat"),
    ("POST", "/v1/sessions/{session_id}/chat/stream"),
    ("POST", "/v1/sessions/{session_id}/fork"),
    ("GET", "/v1/jobs"),
    ("POST", "/v1/jobs"),
    ("GET", "/v1/jobs/{job_id}"),
)


def _parts(path: str) -> tuple[str, ...]:
    return tuple(path.split("/")[1:])


def _compile_templates(
    templates: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    return tuple((method, tmpl, _parts(tmpl)) for method, tmpl in templates)


_COMPILED_HTTP = _compile_templates(HTTP_ROUTE_TEMPLATES)


def normalize_http_route(method: str, path: str) -> str:
    """Return an allowlisted ``METHOD /template`` or ``other``. Never returns raw IDs."""
    if not isinstance(path, str) or not path.startswith("/"):
        return OTHER
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    segs = _parts(path)
    if any(not seg for seg in segs):
        return OTHER
    upper = (method or "GET").upper()
    best: Optional[str] = None
    best_score = (-1, -1)
    for tmpl_method, tmpl, parts in _COMPILED_HTTP:
        if tmpl_method != upper or len(parts) != len(segs):
            continue
        literals = 0
        matched = True
        for part, seg in zip(parts, segs):
            if part.startswith("{") and part.endswith("}"):
                continue
            if part != seg:
                matched = False
                break
            literals += 1
        if not matched:
            continue
        score = (literals, len(parts))
        if score > best_score:
            best_score = score
            best = f"{tmpl_method} {tmpl}"
    return best if best is not None else OTHER


def sanitize_key(name: str, *, prefix: str = "") -> str:
    """Restrict metric keys to fixed safe identifier characters."""
    if not isinstance(name, str) or not name:
        return OTHER
    candidate = f"{prefix}{name}" if prefix else name
    if len(candidate) > 96 or not _SAFE_KEY_RE.fullmatch(candidate):
        return OTHER
    return candidate


def bucket_index(duration_ns: int) -> int:
    """Return index ``0..len(LATENCY_BOUNDS_MS)`` for ``duration_ns``."""
    return bisect_left(_BOUNDS_NS, max(0, int(duration_ns)))


def estimate_quantiles_ms(buckets: list[int], total: int) -> dict[str, Optional[float]]:
    """Upper-edge quantile estimate (ms) from fixed latency buckets."""
    if total <= 0:
        return {"p50_ms": None, "p90_ms": None, "p99_ms": None}
    out: dict[str, Optional[float]] = {}
    for label, q in (("p50_ms", 0.50), ("p90_ms", 0.90), ("p99_ms", 0.99)):
        target = max(1, int((total * q) + 0.999999))
        seen = 0
        est: float = float(LATENCY_BOUNDS_MS[-1])
        for idx, count in enumerate(buckets):
            seen += count
            if seen >= target:
                est = float(LATENCY_BOUNDS_MS[idx]) if idx < len(LATENCY_BOUNDS_MS) else float(LATENCY_BOUNDS_MS[-1])
                break
        out[label] = est
    return out


class _BucketRow:
    __slots__ = (
        "buckets",
        "count",
        "cpu_ns_sum",
        "errors",
        "queue_ns_max",
        "queue_ns_sum",
        "ttfb_ns_max",
        "ttfb_ns_sum",
        "wall_ns_max",
        "wall_ns_sum",
    )

    def __init__(self) -> None:
        self.count = 0
        self.errors = 0
        self.wall_ns_sum = 0
        self.wall_ns_max = 0
        self.cpu_ns_sum = 0
        self.ttfb_ns_sum = 0
        self.ttfb_ns_max = 0
        self.queue_ns_sum = 0
        self.queue_ns_max = 0
        self.buckets = [0] * _NUM_BUCKETS

    def observe(
        self,
        *,
        wall_ns: int,
        cpu_ns: int,
        ttfb_ns: int,
        queue_ns: int,
        error: bool,
    ) -> None:
        w = max(0, int(wall_ns))
        c = max(0, int(cpu_ns))
        t = max(0, int(ttfb_ns))
        q = max(0, int(queue_ns))
        self.count += 1
        if error:
            self.errors += 1
        self.wall_ns_sum += w
        self.wall_ns_max = max(self.wall_ns_max, w)
        self.cpu_ns_sum += c
        self.ttfb_ns_sum += t
        self.ttfb_ns_max = max(self.ttfb_ns_max, t)
        self.queue_ns_sum += q
        self.queue_ns_max = max(self.queue_ns_max, q)
        self.buckets[bucket_index(w)] += 1

    def to_dict(self) -> dict[str, Any]:
        q = estimate_quantiles_ms(self.buckets, self.count)
        avg_ms = round((self.wall_ns_sum / self.count) / 1_000_000.0, 3) if self.count else 0.0
        return {
            "count": self.count,
            "errors": self.errors,
            "wall_ms_sum": round(self.wall_ns_sum / 1_000_000.0, 3),
            "wall_ms_max": round(self.wall_ns_max / 1_000_000.0, 3),
            "wall_ms_avg": avg_ms,
            "cpu_ms_sum": round(self.cpu_ns_sum / 1_000_000.0, 3),
            "ttfb_ms_sum": round(self.ttfb_ns_sum / 1_000_000.0, 3),
            "ttfb_ms_max": round(self.ttfb_ns_max / 1_000_000.0, 3),
            "queue_ms_sum": round(self.queue_ns_sum / 1_000_000.0, 3),
            "queue_ms_max": round(self.queue_ns_max / 1_000_000.0, 3),
            "p50_ms": q["p50_ms"],
            "p90_ms": q["p90_ms"],
            "p99_ms": q["p99_ms"],
            "buckets": list(self.buckets),
        }


_lock = threading.Lock()
_totals: dict[str, _BucketRow] = {cat: _BucketRow() for cat in CATEGORIES}
_tables: dict[str, dict[str, _BucketRow]] = {cat: {} for cat in CATEGORIES}
_slow_spans: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_SLOW_SAMPLES)
_slow_threshold_ns: int = int(DEFAULT_SLOW_THRESHOLD_MS * 1_000_000)


def set_slow_threshold_ms(ms: float) -> None:
    global _slow_threshold_ns
    with _lock:
        _slow_threshold_ns = max(0, int(float(ms) * 1_000_000))


def record(
    category: str,
    key: str,
    *,
    wall_ns: int,
    cpu_ns: int = 0,
    ttfb_ns: int = 0,
    queue_ns: int = 0,
    error: bool = False,
    status: Optional[int] = None,
) -> None:
    """Record one completed timing observation in a bounded category table."""
    if category not in _tables:
        return
    safe_key = key if category in ("http", "api_server") else sanitize_key(key)
    w = max(0, int(wall_ns))
    with _lock:
        _totals[category].observe(
            wall_ns=w, cpu_ns=cpu_ns, ttfb_ns=ttfb_ns, queue_ns=queue_ns, error=error,
        )
        table = _tables[category]
        row = table.get(safe_key)
        if row is None:
            named = len(table) - (1 if OTHER in table else 0)
            if safe_key != OTHER and named >= MAX_KEYS_PER_CATEGORY:
                safe_key = OTHER
                row = table.get(OTHER)
            if row is None:
                row = _BucketRow()
                table[safe_key] = row
        row.observe(
            wall_ns=w, cpu_ns=cpu_ns, ttfb_ns=ttfb_ns, queue_ns=queue_ns, error=error,
        )
        if w >= _slow_threshold_ns:
            entry: dict[str, Any] = {
                "category": category,
                "key": safe_key,
                "wall_ms": round(w / 1_000_000.0, 2),
                "cpu_ms": round(max(0, int(cpu_ns)) / 1_000_000.0, 2),
                "at": round(time.time(), 3),
            }
            if ttfb_ns > 0:
                entry["ttfb_ms"] = round(ttfb_ns / 1_000_000.0, 2)
            if queue_ns > 0:
                entry["queue_ms"] = round(queue_ns / 1_000_000.0, 2)
            if error:
                entry["error"] = True
            if status is not None:
                entry["status"] = int(status)
            _slow_spans.append(entry)


@contextmanager
def stage(category: str, key: str, *, queue_ns: int = 0) -> Iterator[None]:
    """Context manager recording wall & thread-CPU duration for one stage."""
    t0 = time.perf_counter_ns()
    c0 = time.thread_time_ns()
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        record(
            category,
            key,
            wall_ns=time.perf_counter_ns() - t0,
            cpu_ns=time.thread_time_ns() - c0,
            queue_ns=queue_ns,
            error=failed,
        )


def make_aiohttp_timing_middleware():
    """Return an aiohttp middleware recording ``api_server`` route latencies."""
    from aiohttp import web

    @web.middleware
    async def _timing_middleware(request, handler):
        t0 = time.perf_counter_ns()
        status: Optional[int] = None
        failed = False
        try:
            resp = await handler(request)
            status = getattr(resp, "status", None)
            if status is not None and int(status) >= 500:
                failed = True
            return resp
        except web.HTTPException as exc:
            status = exc.status
            failed = exc.status >= 500
            raise
        except BaseException:
            failed = True
            raise
        finally:
            path = getattr(request, "path", "") or ""
            # Strip /p/<profile> multiplex prefix so profile names never enter route keys.
            if path.startswith("/p/"):
                parts = path.split("/", 3)
                path = "/" + parts[3] if len(parts) > 3 else "/"
            key = normalize_http_route(getattr(request, "method", "GET") or "GET", path)
            record(
                "api_server",
                key,
                wall_ns=time.perf_counter_ns() - t0,
                error=failed,
                status=status,
            )

    return _timing_middleware


def snapshot() -> dict[str, Any]:
    """Return an immutable snapshot of all categories, histograms, and slow spans."""
    with _lock:
        cats: dict[str, Any] = {}
        for cat in CATEGORIES:
            cats[cat] = {
                "totals": _totals[cat].to_dict(),
                "keys": {k: row.to_dict() for k, row in _tables[cat].items()},
            }
        slow = list(_slow_spans)
        thresh_ms = round(_slow_threshold_ns / 1_000_000.0, 2)
        mono = time.monotonic_ns()
        wall = time.time_ns()
    return {
        "version": 1,
        "bounds_ms": list(LATENCY_BOUNDS_MS),
        "slow_threshold_ms": thresh_ms,
        "categories": cats,
        "slow_spans": slow,
        "monotonic_ns": mono,
        "time_ns": wall,
    }


def _clear_locked() -> None:
    global _slow_threshold_ns
    for cat in CATEGORIES:
        _totals[cat] = _BucketRow()
        _tables[cat].clear()
    _slow_spans.clear()
    _slow_threshold_ns = int(DEFAULT_SLOW_THRESHOLD_MS * 1_000_000)


def reset() -> None:
    """Reset all timing counters (tests)."""
    with _lock:
        _clear_locked()


def _after_fork_child() -> None:
    global _lock
    _lock = threading.Lock()
    _clear_locked()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_child)
