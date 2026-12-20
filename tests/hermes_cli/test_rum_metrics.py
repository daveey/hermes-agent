"""RUM wire privacy, bounds, atomicity and existing session authentication."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli.observability.rum import ACTION_NAME, ERROR_NAME, RECONNECT_NAME, RumMetrics
from hermes_cli.web_routers import http_metrics


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(http_metrics, "RUM_METRICS", RumMetrics())
    app = FastAPI()
    app.include_router(http_metrics.router)
    with TestClient(app) as client:
        yield client


def test_batch_histogram_and_counters(client):
    events = [
        {"type": "action", "action": "session_switch", "duration_seconds": 2.5},
        {"type": "sse_reconnect", "reason": "eof"},
        {"type": "ui_error", "kind": "rpc_timeout"},
    ]
    assert client.post("/api/metrics/rum", json={"events": events}).status_code == 204
    response = client.get("/api/metrics")
    assert response.headers["cache-control"] == "no-store"
    text = response.text
    assert f'{ACTION_NAME}_bucket{{action="session_switch",le="1"}} 0' in text
    assert f'{ACTION_NAME}_bucket{{action="session_switch",le="2.5"}} 1' in text
    assert f'{ACTION_NAME}_bucket{{action="session_switch",le="+Inf"}} 1' in text
    assert f'{ACTION_NAME}_sum{{action="session_switch"}} 2.5' in text
    assert f'{ACTION_NAME}_count{{action="session_switch"}} 1' in text
    assert f'{RECONNECT_NAME}{{reason="eof"}} 1' in text
    assert f'{ERROR_NAME}{{kind="rpc_timeout"}} 1' in text


@pytest.mark.parametrize("bad", [
    {"type": "action", "action": "private@example.invalid", "duration_seconds": 1},
    {"type": "sse_reconnect", "reason": "private@example.invalid"},
    {"type": "ui_error", "kind": "private@example.invalid"},
    {"type": "ui_error", "kind": "ssh_drop", "message": "private@example.invalid"},
    {"type": "unknown"},
    *({"type": "action", "action": "cold_boot", "duration_seconds": value}
      for value in [-1, 3601, "1", True, None]),
])
def test_invalid_event_rejects_entire_batch_without_echo(client, bad):
    before = client.get("/api/metrics").text
    response = client.post("/api/metrics/rum", json={"events": [
        {"type": "ui_error", "kind": "ssh_drop"}, bad,
    ]})
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid RUM batch"}
    assert client.get("/api/metrics").text == before


@pytest.mark.parametrize("payload", [b"{", b"null", b"[]", b'{"events":[]}',
    b'{"events":[],"session_id":"private"}',
    b'{"events":[{"type":"action","action":"cold_boot","duration_seconds":NaN}]}',
    b'{"events":[{"type":"action","action":"cold_boot","duration_seconds":Infinity}]}',
])
def test_malformed_and_nonfinite(client, payload):
    assert client.post("/api/metrics/rum", content=payload).status_code == 422


def test_batch_and_actual_stream_byte_limits(client):
    event = {"type": "ui_error", "kind": "ssh_drop"}
    assert client.post("/api/metrics/rum", json={"events": [event] * 100}).status_code == 204
    before = client.get("/api/metrics").text
    assert client.post("/api/metrics/rum", json={"events": [event] * 101}).status_code == 422
    assert client.post("/api/metrics/rum", content=iter([b" " * 8192] * 3)).status_code == 413
    assert client.get("/api/metrics").text == before


def test_real_app_requires_existing_session_auth(monkeypatch):
    from hermes_cli import web_server

    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "test-operator-token")
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(http_metrics, "RUM_METRICS", RumMetrics())
    with TestClient(web_server.app) as client:
        payload = {"events": [{"type": "ui_error", "kind": "ssh_drop"}]}
        assert client.post("/api/metrics/rum", json=payload).status_code == 401
        assert client.post("/api/metrics/rum", json=payload,
                           headers={"Authorization": "Bearer forged"}).status_code == 401
        headers = {"Authorization": "Bearer test-operator-token"}
        assert client.post("/api/metrics/rum", json=payload, headers=headers).status_code == 204
        assert f'{ERROR_NAME}{{kind="ssh_drop"}} 1' in client.get("/api/metrics", headers=headers).text

@pytest.mark.parametrize("action", ["lane_deck_load", "session_panel_load"])
def test_side_panel_actions(client, action):
    assert client.post("/api/metrics/rum", json={"events": [
        {"type": "action", "action": action, "duration_seconds": 0.5}
    ]}).status_code == 204
    assert f'{ACTION_NAME}_count{{action="{action}"}} 1' in client.get("/api/metrics").text


@pytest.mark.parametrize("phase", ["admission", "ssh_transport", "http_transport", "response_decode", "ipc_roundtrip"])
def test_throughput_phases_are_closed_and_do_not_change_rpc_samples(client, phase):
    from hermes_cli.observability.rum import PHASE_NAME, RPC_NAME
    before = [line for line in client.get("/api/metrics").text.splitlines() if line.startswith(RPC_NAME)]
    assert client.post("/api/metrics/rum", json={"events": [
        {"type": "rpc_phase", "phase": phase, "duration_seconds": 0.25},
        {"type": "rpc_phase", "phase": phase, "duration_seconds": 2.5},
    ]}).status_code == 204
    text = client.get("/api/metrics").text
    assert f'{PHASE_NAME}_bucket{{phase="{phase}",le="0.1"}} 0' in text
    assert f'{PHASE_NAME}_bucket{{phase="{phase}",le="2.5"}} 2' in text
    assert f'{PHASE_NAME}_bucket{{phase="{phase}",le="+Inf"}} 2' in text
    assert f'{PHASE_NAME}_sum{{phase="{phase}"}} 2.75' in text
    assert [line for line in text.splitlines() if line.startswith(RPC_NAME)] == before


@pytest.mark.parametrize("overrides", [
    {"phase": "private@example.com"}, {"route": "/private"},
    {"duration_seconds": -1}, {"duration_seconds": 3601},
    {"duration_seconds": True}, {"duration_seconds": "1"},
])
def test_phase_invalid_batch_is_atomic(client, overrides):
    before = client.get("/api/metrics").text
    response = client.post("/api/metrics/rum", json={"events": [
        {"type": "rpc_phase", "phase": "admission", "duration_seconds": 1.0},
        {"type": "rpc_phase", "phase": "ssh_transport", "duration_seconds": 1.0, **overrides},
    ]})
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid RUM batch"}
    assert client.get("/api/metrics").text == before


def test_rpc_histogram_is_closed_cumulative_and_method_partitioned(client):
    from hermes_cli.observability.rum import RPC_NAME
    events = [{"type": "rpc", "route": "/api/sessions/{session_id}/messages", "method": method,
               "duration_seconds": duration} for method, duration in [("GET", 0.1), ("GET", 2.5), ("POST", 5.0)]]
    assert client.post("/api/metrics/rum", json={"events": events}).status_code == 204
    text = client.get("/api/metrics").text
    labels = 'route="/api/sessions/{session_id}/messages",method="GET"'
    assert f'{RPC_NAME}_bucket{{{labels},le="0.05"}} 0' in text
    assert f'{RPC_NAME}_bucket{{{labels},le="0.1"}} 1' in text
    assert f'{RPC_NAME}_bucket{{{labels},le="2.5"}} 2' in text
    assert f'{RPC_NAME}_bucket{{{labels},le="+Inf"}} 2' in text
    assert f'{RPC_NAME}_sum{{{labels}}} 2.6' in text
    assert f'{RPC_NAME}_count{{{labels}}} 2' in text


@pytest.mark.parametrize("overrides", [
    {"route": "/api/sessions/private@example.com/messages"},
    {"route": "/api/plugins/session-panel/private"},
    {"route": "/api/status?email=private@example.com"},
    {"route": "/api/metrics/rum"}, {"route": "/api/plugins/arbitrary/{route}"},
    {"method": "private@example.com"}, {"method": "get"},
    {"duration_seconds": -1}, {"duration_seconds": 3601}, {"duration_seconds": True},
    {"duration_seconds": "1"}, {"path": "private@example.com"},
])
def test_rpc_invalid_batch_is_atomic_and_does_not_echo(client, overrides):
    before = client.get("/api/metrics").text
    event = {"type": "rpc", "route": "/api/status", "method": "GET", "duration_seconds": 1.0, **overrides}
    response = client.post("/api/metrics/rum", json={"events": [
        {"type": "action", "action": "lane_deck_load", "duration_seconds": 1.0}, event]})
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid RUM batch"}
    assert client.get("/api/metrics").text == before
