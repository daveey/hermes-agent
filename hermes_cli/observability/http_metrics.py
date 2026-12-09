"""Process-local HTTP histograms for an operator's authenticated pull scraper.

No persistence, outbound traffic, profile/session identifiers or shared-metrics
consent coupling. Labels are a closed vocabulary even for unknown plugin routes.
"""
from __future__ import annotations

from threading import Lock
from time import monotonic

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)
NAME = "hermes_backend_http_request_duration_seconds"
_SESSION_SUFFIXES = frozenset(("messages", "timeline", "mutation-snapshot", "latest-descendant"))
_METHODS = frozenset(("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"))


def normalized_route(path: str) -> str | None:
    """Never copy arbitrary route templates, plugin names or IDs into labels."""
    parts = path.rstrip("/").split("/")
    if parts[:3] == ["", "api", "plugins"]:
        return "/api/plugins/*"
    if parts[:3] != ["", "api", "sessions"]:
        return None
    if len(parts) == 3:
        return "/api/sessions"
    if len(parts) == 4:
        return "/api/sessions/{session_id}"
    if len(parts) == 5 and parts[4] in _SESSION_SUFFIXES:
        return "/api/sessions/{session_id}/" + parts[4]
    return "/api/sessions/*"


class HTTPMetrics:
    """Bounded cumulative histograms; one small lock per observation/snapshot."""

    def __init__(self):
        self._lock = Lock()
        self._rows: dict[tuple[str, str, str], tuple[list[int], float, int]] = {}

    def observe(self, route: str, method: str, status: int, duration: float) -> None:
        method = method if method in _METHODS else "OTHER"
        status_class = str(status // 100) + "xx" if 100 <= status < 600 else "error"
        with self._lock:
            buckets, total, count = self._rows.get((route, method, status_class), ([0] * len(BUCKETS), 0.0, 0))
            for index, bound in enumerate(BUCKETS):
                buckets[index] += int(duration <= bound)
            self._rows[route, method, status_class] = buckets, total + duration, count + 1

    def render(self) -> str:
        with self._lock:
            rows = [(key, list(buckets), total, count)
                    for key, (buckets, total, count) in sorted(self._rows.items())]
        lines = [f"# HELP {NAME} Backend ingress to final response body, excluding SSH/proxy transit.",
                 f"# TYPE {NAME} histogram"]
        for (route, method, status), buckets, total, count in rows:
            labels = f'route="{route}",method="{method}",status_class="{status}"'
            for bound, value in zip(BUCKETS, buckets):
                lines.append(f'{NAME}_bucket{{{labels},le="{bound:g}"}} {value}')
            lines.extend((f'{NAME}_bucket{{{labels},le="+Inf"}} {count}',
                          f'{NAME}_sum{{{labels}}} {total}', f'{NAME}_count{{{labels}}} {count}'))
        return "\n".join(lines) + "\n"


HTTP_METRICS = HTTPMetrics()


class HTTPMetricsMiddleware:
    """Pure ASGI: no body buffering or changes to authentication/streaming."""

    def __init__(self, app, metrics=None, clock=monotonic):
        self.app = app
        self.metrics = metrics if metrics is not None else HTTP_METRICS
        self.clock = clock

    async def __call__(self, scope, receive, send):
        route = normalized_route(scope.get("path", "")) if scope["type"] == "http" else None
        if route is None:
            return await self.app(scope, receive, send)
        start, status, observed = self.clock(), 0, False

        def observe():
            nonlocal observed
            if not observed:
                observed = True
                self.metrics.observe(route, scope.get("method", "OTHER"), status, max(0.0, self.clock() - start))

        async def measured_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                observe()

        try:
            return await self.app(scope, receive, measured_send)
        finally:
            # Disconnected, cancelled and raised responses are still observed;
            # status=error distinguishes incomplete transfers from completed HTTP.
            if not observed:
                status = 0
                observe()
