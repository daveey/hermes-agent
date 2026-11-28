"""Real serve auth/ASGI binding; metadata never settles or inventories the ledger."""
import os
import threading
from collections import deque

from fastapi.testclient import TestClient
import pytest

from hermes_cli import code_attestation as ca, runtime_evidence as evidence, web_server as ws
from tests.pm import test_activation_receipt as activation_fixtures

payload = activation_fixtures.payload


@pytest.fixture
def ledger(monkeypatch, tmp_path):
    # Real unsupported-route constructor: retains hard refusal, never installs a hook.
    ledger = ca.Attestation(tmp_path, 'a' * 40, _install_key=ca._INSTALL_KEY)
    assert ledger._refused
    ledger._unknown = {"secret-path:/private/token"}
    ledger._pending = deque([object()])
    monkeypatch.setattr(ca, "_installed", ledger)
    def forbidden(*args, **kwargs):
        pytest.fail("HTTP attempted inventory/settlement")
    for name in ("_settle", "_inventory_modules", "unknowns", "dependency_receipts"):
        monkeypatch.setattr(ledger, name, forbidden)
    monkeypatch.setattr(ca, "diagnostic_snapshot", forbidden)
    return ledger


def test_authenticated_metadata_and_session_boot_binding(ledger):
    client = TestClient(ws.app)
    paths = ["/api/runtime/evidence", *sorted(evidence.SESSION_READ_PATHS)]
    for path in paths:
        denied = client.get(path)
        assert denied.status_code == 401
        assert "x-hermes-boot-id" not in denied.headers
    client.headers[ws._SESSION_HEADER_NAME] = ws._SESSION_TOKEN
    response = client.get("/api/runtime/evidence")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["process"]["pid"] == os.getpid()
    assert not data["full_provenance"]
    assert data["ledger"]["unknown_count"] == 1
    assert data["ledger"]["pending_count"] == 1
    assert data["ledger"]["refused"]
    assert "secret-path" not in response.text
    assert "private" not in response.text
    for path in sorted(evidence.SESSION_READ_PATHS):
        result = client.get(path)
        assert result.status_code != 401
        assert result.headers["x-hermes-boot-id"] == data["process"]["boot_id"]
        assert result.headers["x-hermes-process-id"] == str(os.getpid())
    assert len(ledger._pending) == 1
    assert ledger._unknown == {"secret-path:/private/token"}


def test_unavailable_and_contended_ledger(ledger, monkeypatch):
    held, release = threading.Event(), threading.Event()
    def hold():
        with ledger._lock:
            held.set()
            assert release.wait(10)
    worker = threading.Thread(target=hold)
    worker.start()
    assert held.wait(10)
    try:
        assert evidence.ledger_metadata()["reason"] == "ledger_busy"
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()
    monkeypatch.setattr(ledger, "_pid", -1)
    assert evidence.ledger_metadata()["reason"] == "inherited_ledger"
    monkeypatch.setattr(ca, "_installed", None)
    result = evidence.ledger_metadata()
    assert result["reason"] == "not_installed"
    assert result["unknown_count"] is None
    assert not result["full_provenance"]


def test_http_unavailable_and_cookie_gate_unchanged(monkeypatch):
    monkeypatch.setattr(ca, "_installed", None)
    client = TestClient(ws.app)
    client.headers[ws._SESSION_HEADER_NAME] = ws._SESSION_TOKEN
    result = client.get("/api/runtime/evidence")
    assert result.status_code == 200
    assert result.json()["ledger"]["state"] == "unavailable"
    assert result.json()["ledger"]["unknown_count"] is None
    monkeypatch.setattr(ws.app.state, "auth_required", True, raising=False)
    for path in ("/api/runtime/evidence", "/api/sessions"):
        denied = client.get(path)
        assert denied.status_code == 401
        assert "x-hermes-boot-id" not in denied.headers


def test_boot_identity_replaced_for_different_process(monkeypatch):
    old = evidence.process_identity()
    monkeypatch.setattr(evidence, "_identity", {"pid": -1, "boot_id": old["boot_id"]})
    new = evidence.process_identity()
    assert new["pid"] == os.getpid()
    assert new["boot_id"] != old["boot_id"]
    assert evidence.process_identity() == new


def test_http_selected_activation_is_same_process(payload, monkeypatch):
    import hashlib
    from pm import environments
    monkeypatch.setattr(ca, '_installed', None)
    root, selected = payload
    client = TestClient(ws.app)
    client.headers[ws._SESSION_HEADER_NAME] = ws._SESSION_TOKEN
    environments.activate_dependencies(root)
    result = client.get('/api/runtime/evidence').json()
    assert result['activation']['completed']
    assert result['activation']['pid'] == result['process']['pid'] == os.getpid()
    assert result['activation']['selected_site_path_sha256'] == hashlib.sha256(
        str(selected).encode('utf-8', 'surrogatepass')).hexdigest()
    response = client.get('/api/sessions')
    assert response.headers['x-hermes-boot-id'] == result['process']['boot_id']


def test_bounded_private_projection_of_retained_rows(ledger):
    import hashlib
    import json
    secret = '/private/token/config.yaml'
    ledger._units = [{"filename": secret, "source_sha256": 'b' * 64,
                      "generation": secret,
                      "git_blob": 'c' * 40, "kind": secret, "token": secret,
                      "producer_distribution": {"config": secret}}] * (evidence.MAX_ROWS + 3)
    ledger._dep_unit(secret, 'dependency:private', 'd' * 64, 'source')
    ledger._seed = [{"path": 'x' * (evidence.MAX_TEXT + 1), "git_blob": 'e' * 40}]
    result = evidence.ledger_metadata()
    rows = result['executed_units']
    assert rows['total'] == evidence.MAX_ROWS + 3
    assert rows['included'] == evidence.MAX_ROWS and rows['truncated']
    assert rows['entries'][0]['filename_sha256'] == hashlib.sha256(secret.encode()).hexdigest()
    assert rows['entries'][0]['source_sha256'] == 'b' * 64
    assert rows['entries'][0]['git_blob'] == 'c' * 40
    assert result['dependency_units']['entries'][0]['sha256'] == 'd' * 64
    assert result['bootstrap_seeds']['entries'][0]['withheld_field_count'] == 1
    assert secret not in json.dumps(result)
    assert result['refused'] and not result['comparisons_settled']


def test_identity_first_use_is_thread_safe(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setattr(evidence, '_identity', None)
    barrier = threading.Barrier(8)
    def read(_):
        barrier.wait(timeout=10)
        return evidence.process_identity()['boot_id']
    with ThreadPoolExecutor(max_workers=8) as pool:
        identities = list(pool.map(read, range(8)))
    assert len(set(identities)) == 1


@pytest.mark.platforms('posix')
def test_fork_resets_identity_and_activation_locked_mutexes():
    import json
    import select
    from pm import activation_receipt
    old = evidence.process_identity()
    token = activation_receipt.begin()
    activation_receipt.finish(token, 'activated', '/parent/site-packages')
    read_fd, write_fd = os.pipe()
    # Fork with both mutexes held: the child must not try to acquire either.
    with evidence._identity_lock, activation_receipt._lock:
        pid = os.fork()
        if pid == 0:
            try:
                os.close(read_fd)
                value = {'identity': evidence.process_identity(),
                         'activation': activation_receipt.observation()}
                os.write(write_fd, json.dumps(value).encode())
            finally:
                os._exit(0)
    os.close(write_fd)
    try:
        if not select.select([read_fd], [], [], 10)[0]:
            import signal
            os.kill(pid, signal.SIGKILL)
            pytest.fail('fork child blocked on inherited mutex')
        value = json.loads(os.read(read_fd, 4096))
        assert value['identity']['pid'] == pid
        assert value['identity']['boot_id'] != old['boot_id']
        assert value['activation']['state'] == 'unknown'
    finally:
        os.close(read_fd)
        os.waitpid(pid, 0)


def test_session_boot_header_is_scoped_to_session_reads(ledger):
    client = TestClient(ws.app)
    client.headers[ws._SESSION_HEADER_NAME] = ws._SESSION_TOKEN
    # Positive control: the same authenticated client does get the binding.
    assert "x-hermes-boot-id" in client.get("/api/sessions").headers
    for response in (client.get("/api/runtime/evidence"), client.get("/api/status"),
                     client.post("/api/sessions"), client.delete("/api/sessions")):
        assert response.status_code not in (401, 403)
        assert "x-hermes-boot-id" not in response.headers
        assert "x-hermes-process-id" not in response.headers


@pytest.mark.parametrize("status,bound", [(200, True), (404, True), (401, False), (403, False)])
def test_session_boot_header_excludes_downstream_auth_failures(status, bound):
    import asyncio
    from starlette.requests import Request
    from starlette.responses import Response
    request = Request({"type": "http", "method": "GET", "path": "/api/sessions",
                       "headers": [], "query_string": b""})
    async def call_next(_):
        return Response(status_code=status)
    response = asyncio.run(evidence.session_boot_middleware(request, call_next))
    assert response.status_code == status
    assert ("x-hermes-boot-id" in response.headers) is bound
    assert ("x-hermes-process-id" in response.headers) is bound


def test_route_outside_allowlist_is_withheld(ledger, monkeypatch):
    import json
    for route in sorted(evidence.ROUTES):
        monkeypatch.setattr(ledger, "route", route)
        assert evidence.ledger_metadata()["boot"]["route"] == route
    monkeypatch.setattr(ledger, "route", "private-route:/private/token")
    result = evidence.ledger_metadata()
    assert result["boot"]["route"] is None
    assert "private" not in json.dumps(result["boot"])

