"""Bounded, passive ASGI metrics and the real backend auth boundary."""
import asyncio

import pytest

from hermes_cli.observability.http_metrics import HTTPMetrics, HTTPMetricsMiddleware, NAME, normalized_route


@pytest.mark.parametrize("suffix,expected", [
    ("", "/api/sessions/{session_id}"),
    ("/messages", "/api/sessions/{session_id}/messages"),
    ("/timeline", "/api/sessions/{session_id}/timeline"),
    ("/unknown/private", "/api/{other}"),
])
def test_session_identifiers_never_become_labels(suffix, expected):
    assert {normalized_route(f"/api/sessions/private-{i}{suffix}") for i in range(1000)} == {expected}
    assert {normalized_route(f"/api/plugins/private-{i}/arbitrary/{i}") for i in range(1000)} == {"/api/plugins/{other}"}
    assert normalized_route("/api/metrics") is None
    assert normalized_route("/api/sessions-evil/private") == "/api/{other}"


@pytest.mark.parametrize("failure", [False, True])
def test_stream_completion_buckets_and_errors_are_observed_once(failure):
    metrics = HTTPMetrics()
    sent = []
    ticks = iter([1.0, 1.1])

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"one", "more_body": True})
        assert "_count{" not in metrics.render()
        if failure:
            raise RuntimeError("private error")
        await send({"type": "http.response.body", "body": b"two"})

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.disconnect"}

    middleware = HTTPMetricsMiddleware(app, metrics, lambda: next(ticks))
    scope = {"type": "http", "path": "/api/sessions/private/timeline", "method": "GET"}
    if failure:
        with pytest.raises(RuntimeError):
            asyncio.run(middleware(scope, receive, send))
    else:
        asyncio.run(middleware(scope, receive, send))
    text = metrics.render()
    status = "error" if failure else "2xx"
    labels = f'route="/api/sessions/{{session_id}}/timeline",method="GET",status_class="{status}"'
    assert f'{NAME}_count{{{labels}}} 1\n' in text
    assert f'{NAME}_bucket{{{labels},le="0.05"}} 0\n' in text
    assert f'{NAME}_bucket{{{labels},le="0.25"}} 1\n' in text
    assert "private" not in text
    assert len(sent) == (2 if failure else 3)


def test_websocket_and_unrelated_http_are_untouched():
    metrics = HTTPMetrics()
    scopes = []

    async def app(scope, receive, send):
        scopes.append(scope)

    def forbidden_clock():
        pytest.fail("unrelated scopes must not be timed")

    wrapped = HTTPMetricsMiddleware(app, metrics, forbidden_clock)
    for scope in ({"type": "websocket", "path": "/api/sessions/x"},
                  {"type": "http", "path": "/api/metrics"}):
        asyncio.run(wrapped(scope, None, None))
    assert len(scopes) == 2
    assert "_count{" not in metrics.render()


def test_real_app_scrape_requires_existing_session_auth(monkeypatch):
    from fastapi.testclient import TestClient
    from hermes_cli import web_server

    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "test-operator-token")
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    with TestClient(web_server.app) as client:
        assert client.get("/api/metrics").status_code == 401
        assert client.get("/api/metrics", headers={"Authorization": "Bearer forged"}).status_code == 401
        response = client.get("/api/metrics", headers={"Authorization": "Bearer test-operator-token"})
        assert response.status_code == 200
        assert f"# TYPE {NAME} histogram" in response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"].startswith("text/plain")

@pytest.mark.parametrize("path,expected", [
    ("/api/status", "/api/status"),
    ("/api/profiles/?email=private@example.com", "/api/profiles"),
    ("/api/profiles/sessions#private", "/api/profiles/sessions"),
    ("/api/plugins/inbox/items?session_id=private", "/api/plugins/inbox/items"),
    ("/api/plugins/inbox/loops", "/api/plugins/inbox/loops"),
    ("/api/plugins/inbox/loops/view", "/api/plugins/inbox/loops/view"),
    ("/api/plugins/inbox/loops/lanes/private@example.com/role-policy", "/api/plugins/inbox/loops/lanes/{lane}/role-policy"),
    ("/api/plugins/health/snapshot", "/api/plugins/health/snapshot"),
    ("/api/plugins/browser-focus/live/frame?url=private", "/api/plugins/browser-focus/live/frame"),
    ("/api/plugins/browser-focus/live/frame/private", "/api/plugins/{other}"),
    ("/api/plugins/session-panelish/private", "/api/plugins/{other}"),
    ("/api/profiles/private@example.com", "/api/{other}"),
    ("/api/sessions/private/mutation-snapshot", "/api/sessions/{session_id}/mutation-snapshot"),
    ("/api/sessions/private/latest-descendant", "/api/sessions/{session_id}/latest-descendant"),
    ("/api/sessions//messages", "/api/{other}"),
    ("https://private.example/api/status", None),
    ("/api/metrics/rum?secret=private", None),
])
def test_closed_core_and_plugin_routes(path, expected):
    assert normalized_route(path) == expected


@pytest.mark.parametrize("family", ["session-panel", "throughput", "merge-queues", "vetter", "runners", "account-usage", "session-mentions"])
def test_plugin_families_never_copy_subpaths(family):
    assert {normalized_route(f"/api/plugins/{family}/private-{i}/%22email@example.com?x={i}")
            for i in range(1000)} == {f"/api/plugins/{family}/{{route}}"}


def test_ui_listener_observes_authenticated_routes_and_exposes_local_scrape(monkeypatch):
    from fastapi.testclient import TestClient
    from hermes_cli.observability import http_metrics
    from hermes_cli.ui_api.server import create_app
    from hermes_cli.ui_api import server
    metrics = HTTPMetrics()
    monkeypatch.setattr(http_metrics, "HTTP_METRICS", metrics)
    from hermes_cli.web_routers import http_metrics as metrics_router
    monkeypatch.setattr(metrics_router, "HTTP_METRICS", metrics)
    monkeypatch.setattr(server.UIHttpRoutes, "_install", lambda self: None)
    app = create_app(session_token="test-token")
    @app.get("/api/profiles/sessions")
    async def profiles():
        return []
    app.router.routes.insert(0, app.router.routes.pop())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/metrics").status_code == 401
        headers = {"Authorization": "Bearer test-token"}
        assert client.get("/api/profiles/sessions?profile=private", headers=headers).status_code == 200
        response = client.get("/api/metrics", headers=headers)
        assert response.status_code == 200
        assert f'{NAME}_count{{route="/api/profiles/sessions",method="GET",status_class="2xx"}} 1' in response.text
        assert "private" not in response.text

def test_entire_vocabulary_is_closed_and_idempotent():
    from hermes_cli.observability.routes import route_vocabulary
    vocabulary = route_vocabulary()
    for label in vocabulary["exact"] + vocabulary["templates"]:
        assert normalized_route(label) == label
        import re
        path = re.sub(r"\{[^}]+\}", "private%22@example.com", label)
        assert normalized_route(path + "?token=secret#private") == label
