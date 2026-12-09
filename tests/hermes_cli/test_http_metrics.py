"""Bounded, passive ASGI metrics and the real backend auth boundary."""
import asyncio

import pytest

from hermes_cli.observability.http_metrics import HTTPMetrics, HTTPMetricsMiddleware, NAME, normalized_route


@pytest.mark.parametrize("suffix,expected", [
    ("", "/api/sessions/{session_id}"),
    ("/messages", "/api/sessions/{session_id}/messages"),
    ("/timeline", "/api/sessions/{session_id}/timeline"),
    ("/unknown/private", "/api/sessions/*"),
])
def test_session_identifiers_never_become_labels(suffix, expected):
    assert {normalized_route(f"/api/sessions/private-{i}{suffix}") for i in range(1000)} == {expected}
    assert {normalized_route(f"/api/plugins/private-{i}/arbitrary/{i}") for i in range(1000)} == {"/api/plugins/*"}
    assert normalized_route("/api/metrics") is None
    assert normalized_route("/api/sessions-evil/private") is None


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
