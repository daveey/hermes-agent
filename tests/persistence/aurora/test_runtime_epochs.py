"""Epochs use real loopback HTTP, fence foreign owners and never create state.db."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from persistence import AuthorityRefusal, PermanentStoreError, ProfileScope, StoreUnavailable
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
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            key = (query["profile_name"], query.get("install_id"), query.get("profile_home"))
            calls.append(("GET", url.path, query))
            self.respond(200, {"epoch": epochs.get(key)})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(("POST", self.path, body))
            key = (body["profile_name"], body.get("install_id"), body.get("profile_home"))
            epochs[key] = epochs.get(key, 0) + 1
            self.respond(201, {"epoch": epochs[key], **body})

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


@pytest.mark.parametrize("primary", [None, "0", "1"])
@pytest.mark.parametrize("profile", ["default", "coder"])
def test_off_public_epochs_use_existing_home_scope(epoch_plane, tmp_path, monkeypatch, primary, profile):
    backend, calls = epoch_plane
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)
    if primary is not None:
        monkeypatch.setenv("HERMES_AURORA_PRIMARY", primary)
    stores = []
    # Same profile label and install ID, different physical homes: independent clocks.
    for root in (tmp_path / ".hermes", tmp_path / ".bb-hermes"):
        root.mkdir()
        (root / "install_id").write_text("a" * 32 + "\n")
        home = root if profile == "default" else root / "profiles" / profile
        monkeypatch.setenv("HERMES_HOME", str(root))
        store = backend.open(ProfileScope(home, profile))
        stores.append(store)
        assert store.runtime._ctx.coordination_owner is None
        assert store.admissions._ctx.coordination_owner is None
        for name in ("sessions", "messages", "usage", "search", "lineage"):
            assert getattr(store, name)._ctx.coordination_owner is None
        assert store.runtime.current_epoch() is None
        assert store.runtime.begin_epoch(instance_id="gateway") == 1
        assert store.runtime.current_epoch() == 1
        expected = {"install_id": "a" * 32, "profile_home": str(home), "profile_name": profile}
        assert calls[-2] == ("POST", "/v1/runtime/epochs", {**expected, "instance_id": "gateway"})
        assert calls[-1] == ("GET", "/v1/runtime/epochs/latest", expected)
        assert not (home / "state.db").exists()
    assert stores[0].runtime.begin_epoch(instance_id="replacement") == 2
    assert stores[1].runtime.current_epoch() == 1
    assert all(path in {"/v1/runtime/epochs", "/v1/runtime/epochs/latest"} for _, path, _ in calls)


@pytest.mark.parametrize("damage", ["missing", "malformed"])
def test_off_identity_is_never_minted(epoch_plane, tmp_path, monkeypatch, damage):
    backend, calls = epoch_plane
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    identity = tmp_path / "install_id"
    if damage == "malformed":
        identity.write_text("not-an-install-id\n")
        with pytest.raises(StoreUnavailable):
            backend.open(ProfileScope(tmp_path, "default"))
        assert identity.read_text() == "not-an-install-id\n"
    else:
        store = backend.open(ProfileScope(tmp_path, "default"))
        assert store.runtime._ctx.runtime_scope is None
        assert not identity.exists()
    assert not calls


def test_runtime_context_rejects_mixed_or_foreign_scope(tmp_path):
    from persistence.aurora._base import Context
    from persistence.aurora.coordination_cp.transaction import Owner

    scope = ProfileScope(tmp_path, "default")
    owner = Owner("a" * 32, str(tmp_path))
    foreign = Owner("a" * 32, str(tmp_path / "elsewhere"))
    for fields in ({"runtime_scope": foreign}, {"runtime_scope": owner, "coordination_owner": owner}):
        with pytest.raises(PermanentStoreError):
            Context(None, scope, False, **fields)


@pytest.mark.parametrize("failure", [None, "stale_epoch", "owner_mismatch"])
def test_off_mutation_and_admission_wires_keep_scope(tmp_path, monkeypatch, failure):
    from persistence.authority.runtime import Archive

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    (tmp_path / "install_id").write_text("a" * 32 + "\n")
    calls = []

    class Wire:
        base_url = "http://127.0.0.1:4"

        def request(self, method, path, *, query=None, body=None, **kwargs):
            calls.append((method, path, body if body is not None else query))
            if failure:
                raise AuthorityRefusal(failure)
            if path == "/v1/runtime/admissions":
                return {"admissions": [], "has_more": False, "next_after_seq": None}
            if path == "/v1/runtime/recover":
                return {"recovered": 0}
            return {}

        def close(self):
            pass

    backend = AuroraBackend(transport=Wire())
    try:
        store = backend.open(ProfileScope(tmp_path, "default"))
        operations = [
            lambda: store.runtime.mutate(7, principal_id="principal", session_id="session",
                request_id="request", expected_revision=0, command=Archive(archived=True)),
            lambda: store.admissions.list(session_id="session"),
            lambda: store.admissions.match(request_id="request"),
            lambda: store.admissions.get(admission_id="admission"),
            lambda: store.admissions.recover(epoch=7),
        ]
        for operation in operations:
            if failure:
                with pytest.raises(AuthorityRefusal, match=failure):
                    operation()
            else:
                operation()
        assert [path for _, path, _ in calls] == [
            "/v1/sessions/session/mutate", "/v1/sessions/session/admissions", "/v1/runtime/admissions",
            "/v1/admissions/admission", "/v1/runtime/recover",
        ]
        for _, _, fields in calls:
            assert fields["install_id"] == "a" * 32
            assert fields["profile_home"] == str(tmp_path)
            assert fields["profile_name"] == "default"
            assert "physical_owner" not in fields
        assert calls[0][2]["epoch"] == calls[-1][2]["epoch"] == 7
    finally:
        backend.close()
