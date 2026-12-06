"""Epochs use real loopback HTTP, fence foreign owners and never create state.db."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from persistence import AuthorityRefusal, PermanentStoreError, ProfileScope
from persistence.aurora import AuroraBackend
from persistence.aurora._transport import AuroraTransport
from tests.persistence.aurora.legacy_wire import label_store


@pytest.fixture
def epoch_plane(tmp_path):
    # Wire shapes from CP runtime.py's allocation/latest handlers. A real CP +
    # PostgreSQL run is retained separately by the gateway acceptance probe.
    calls, epochs = [], {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, payload):
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            from urllib.parse import parse_qs, urlsplit

            url = urlsplit(self.path)
            profile = parse_qs(url.query)["profile_name"][0]
            calls.append(("GET", url.path, profile))
            self.respond(200, {"epoch": epochs.get(profile)})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(("POST", self.path, body))
            profile = body["profile_name"]
            epochs[profile] = epochs.get(profile, 0) + 1
            self.respond(201, {"epoch": epochs[profile], **body})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    transport = AuroraTransport(base_url=f"http://127.0.0.1:{server.server_port}")
    backend = AuroraBackend(transport=transport)
    try:
        yield backend, calls
    finally:
        backend.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_epoch_profile_binding_and_readback(epoch_plane, tmp_path, monkeypatch):
    backend, calls = epoch_plane
    from gateway import runtime_ownership

    monkeypatch.setattr(runtime_ownership, "held_by_this_process", lambda home: False)
    monkeypatch.setattr(runtime_ownership, "runtime_lock_held_elsewhere", lambda home: True)
    runtime = label_store(backend, ProfileScope(profile_dir=tmp_path / "first", name="first")).runtime
    other = label_store(backend, ProfileScope(profile_dir=tmp_path / "second", name="second")).runtime
    assert runtime.current_epoch() is None
    assert runtime.begin_epoch(instance_id="owner-a") == 1
    assert runtime.current_epoch() == 1
    assert runtime.begin_epoch(instance_id="owner-b") == 2
    assert other.current_epoch() is None
    assert other.begin_epoch(instance_id="owner-a") == 1
    assert calls[1] == ("POST", "/v1/runtime/epochs", {"profile_name": "first", "instance_id": "owner-a"})
    assert not (tmp_path / "first").exists()


def test_foreign_gateway_refuses_epoch_without_http(epoch_plane, tmp_path, monkeypatch):
    from gateway import runtime_ownership

    backend, calls = epoch_plane
    (tmp_path / "gateway.lock").touch()
    monkeypatch.setattr(runtime_ownership, "held_by_this_process", lambda home: False)
    monkeypatch.setattr(runtime_ownership, "runtime_lock_held_elsewhere", lambda home: True)
    runtime = label_store(backend, ProfileScope(profile_dir=tmp_path, name="default"), read_only=backend._read_only).runtime
    with pytest.raises(AuthorityRefusal) as caught:
        runtime.begin_epoch(instance_id="would-steal")
    assert caught.value.reason == "ownership_conflict"
    assert not calls
    monkeypatch.setattr(runtime_ownership, "held_by_this_process", lambda home: True)
    assert runtime.begin_epoch(instance_id="owner") == 1


def test_read_only_and_invalid_epoch_allocate_nothing(epoch_plane, tmp_path):
    _, calls = epoch_plane
    backend = AuroraBackend(read_only=True)
    try:
        runtime = label_store(backend, ProfileScope(profile_dir=tmp_path, name="default"), read_only=backend._read_only).runtime
        with pytest.raises(PermanentStoreError):
            runtime.begin_epoch(instance_id="owner")
    finally:
        backend.close()
    runtime = label_store(epoch_plane[0], ProfileScope(profile_dir=tmp_path, name="default")).runtime
    for invalid in ["", "x" * 1025, None]:
        with pytest.raises(AuthorityRefusal):
            runtime.begin_epoch(instance_id=invalid)
    assert not calls
