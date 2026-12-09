"""Completion wire contract through the real HTTP transport, without CP/PG execution."""
import inspect
import hashlib
import json
import threading
from dataclasses import FrozenInstanceError, asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from hermes_cli.control_plane import ControlPlaneClient
from persistence import ProfileScope
from persistence.authority.completions import (
    ClaimedCompletion, CompletionRepository, OwnerCredential, TerminalEnrollment, TerminalPayload,
)
from persistence.aurora._backend import AuroraBackend
from persistence.aurora._transport import AuroraTransport
from persistence.core.errors import AuthorityRefusal, CapabilityUnsupported, PermanentStoreError, TransientStoreError

UUID = "11111111-1111-4111-8111-111111111111"
TOKEN = "secret-owner-token-" * 3
OWNER = dict(profile_name="work", conversation_id="root", session_id="s", runtime_id="r",
             incarnation=UUID, expires_at="2026-12-01T00:00:00Z", released=False)
RECEIPT = dict(receipt_id=UUID, profile_name="work", producer_id="p", session_id="s",
               conversation_id="root", owner_incarnation=UUID, payload_digest="a" * 64, wake_seq=17)
BINDING = dict(profile_name="work", job_id="j", card_id="c", hold_id=UUID, ask_id="a", originating_run_id=UUID)
RESULT = dict(**BINDING, receipt_id="terminal-receipt", payload_digest="b" * 64, outcome="ran",
              comment_id=3, event_id=4, state_event_seq=19, card_version=8, card_status="ready")


@pytest.fixture
def completion_server(tmp_path):
    state = SimpleNamespace(calls=[], result={}, status=200)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def dispatch(self):
            url = urlsplit(self.path)
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else None
            state.calls.append((self.command, url.path, parse_qs(url.query), dict(self.headers), body))
            raw = json.dumps(state.result).encode()
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = dispatch
        do_POST = dispatch

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = ControlPlaneClient(f"http://127.0.0.1:{server.server_port}", token="cp-token")
    backend = AuroraBackend(transport=AuroraTransport(client))
    scope = ProfileScope(tmp_path, "work")
    # These are label-route protocol fixtures, not operational constructors.
    from tests.persistence.aurora.legacy_wire import label_store
    store = label_store(backend, scope)
    state.repo = store.completions
    state.backend, state.scope = backend, scope
    try:
        yield state
    finally:
        backend.close()
        server.shutdown()
        server.server_close()
        thread.join()


def credential():
    return OwnerCredential("s", "r", UUID, TOKEN)


def test_owner_lifecycle_and_required_null_fence(completion_server):
    cp = completion_server
    assert isinstance(cp.repo, CompletionRepository)
    cp.result = {"owner": None}
    assert cp.repo.get_owner(session_id="s") is None
    cp.result = {"owner": OWNER, "owner_token": TOKEN}
    registered = cp.repo.register_owner(session_id="s", runtime_id="r", expected_revision=0,
                                      expected_generation=0, expected_incarnation=None)
    assert registered.owner.incarnation == UUID
    assert TOKEN not in repr(registered) and TOKEN not in repr(credential())
    body = cp.calls[-1][-1]
    assert body == dict(profile_name="work", session_id="s", runtime_id="r", expected_revision=0,
                        expected_generation=0, expected_incarnation=None, owner_token=None, ttl_seconds=300)
    with pytest.raises(FrozenInstanceError):
        registered.owner.released = True
    cp.result = {"owner": OWNER}
    assert cp.repo.renew_owner(credential=credential()).released is False
    assert cp.calls[-1][-1] == {"profile_name": "work", **asdict(credential())}
    cp.result = {"owner": {**OWNER, "released": True}}
    assert cp.repo.release_owner(credential=credential()).released is True
    assert cp.calls[-1][1] == "/v1/inline-owners/release"


def test_admit_digest_pending_header_claim_and_ack(completion_server):
    cp = completion_server
    cp.result = RECEIPT
    payload = {"z": "é", "a": [1, 1.0, {"b": False}]}
    assert cp.repo.admit(session_id="s", producer_id="p", payload=payload).wake_seq == 17
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    assert cp.calls[-1][-1] == dict(profile_name="work", session_id="s", producer_id="p", payload=payload,
                                  payload_digest=hashlib.sha256(raw.encode()).hexdigest())
    status = dict(receipt=RECEIPT, state="queued", claim_id=None)
    cp.result = {"items": [status]}
    pending = cp.repo.pending(credential=credential())
    assert pending[0].claim_id is None
    _, path, query, headers, body = cp.calls[-1]
    assert path == "/v1/producer-completions" and body is None
    assert query == dict(profile_name=["work"], session_id=["s"], runtime_id=["r"], incarnation=[UUID])
    assert TOKEN not in json.dumps(query)
    assert {k.lower(): v for k, v in headers.items()}["x-hermes-inline-owner-token"] == TOKEN
    assert headers["Authorization"] == "Bearer cp-token"
    cp.result = dict(receipt=RECEIPT, state="claimed", claim_id=UUID, payload=payload)
    claimed = cp.repo.claim(credential=credential(), producer_id="p", claim_id=UUID)
    assert isinstance(claimed, ClaimedCompletion) and claimed.payload == payload
    assert cp.calls[-1][-1] == dict(profile_name="work", **asdict(credential()), producer_id="p", claim_id=UUID)
    cp.result = dict(receipt=RECEIPT, state="acked", claim_id=UUID)
    assert cp.repo.ack(credential=credential(), producer_id="p", claim_id=UUID).state == "acked"
    replay = cp.repo.claim(credential=credential(), producer_id="p", claim_id=UUID)
    assert not isinstance(replay, ClaimedCompletion)
    assert cp.repo.get(producer_id="p").receipt.receipt_id == UUID
    assert cp.calls[-1][1] == "/v1/producer-completions/p"


def test_terminal_enrollment_reconcile_and_readback(completion_server):
    cp = completion_server
    enrollment = TerminalEnrollment("c", "j", UUID, UUID, 7, None)
    cp.result = {"binding": BINDING}
    assert cp.repo.enroll_terminal(enrollment=enrollment).ask_id == "a"
    expected = dict(profile_name="work", job_id="j", hold_id=UUID, originating_run_id=UUID,
                    expected_card_version=7, expected_current_run_id=None)
    assert cp.calls[-1][-1] == expected
    assert cp.calls[-1][1] == "/v1/cards/c/terminal-reconciliations/enroll"
    cp.result = RESULT
    payload = TerminalPayload("ran", "finished é")
    assert cp.repo.reconcile_terminal(enrollment=enrollment, receipt_id="terminal-receipt", payload=payload).comment_id == 3
    body = cp.calls[-1][-1]
    assert {k: body[k] for k in expected} == expected
    assert body["payload"] == asdict(payload)
    raw = json.dumps(asdict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert body["payload_digest"] == hashlib.sha256(raw.encode()).hexdigest()
    assert cp.repo.get_receipt(card_id="c", receipt_id="terminal-receipt").state_event_seq == 19
    assert cp.calls[-1][1] == "/v1/cards/c/terminal-reconciliations/terminal-receipt"


def test_capabilities_absence_and_malformed_response(completion_server):
    cp = completion_server
    cp.result = dict(inline_owners_v1=True, producer_completions_v1=True,
                     terminal_reconciliations_v1=True, runtime_consumer=False, migration="042_producer_completions.sql")
    capabilities = cp.repo.capabilities()
    assert capabilities.runtime_consumer is False
    assert capabilities.current_run_transfer_v1 is False
    assert capabilities.structural_ask_requests_v1 is False
    assert cp.calls[-1][2] == {"card_authority": ["true"], "current_run_transfer": ["true"],
                               "structural_ask_requests": ["true"]}
    cp.result = {**cp.result, "current_run_transfer_v1": True}
    assert cp.repo.capabilities().current_run_transfer_v1 is True
    cp.result = {**cp.result, "current_run_transfer_v1": "true"}
    with pytest.raises(PermanentStoreError):
        cp.repo.capabilities()
    cp.status = 404
    assert cp.repo.get(producer_id="p") is None
    assert cp.repo.get_receipt(card_id="c", receipt_id="receipt") is None
    cp.status = 200
    cp.result = dict(receipt=RECEIPT, state="queued", claim_id=None, payload=None)
    with pytest.raises(PermanentStoreError):
        cp.repo.get(producer_id="p")
    cp.result = dict(receipt={**RECEIPT, "wake_seq": None}, state="queued", claim_id=None)
    with pytest.raises(PermanentStoreError):
        cp.repo.get(producer_id="p")


@pytest.mark.parametrize("reason", ["lock_busy", "lineage_conflict", "inline_owner_mismatch", "terminal_job_unbound",
                                  "terminal_receipt_conflict", "completion_claim_conflict"])
def test_conflict_translation(completion_server, reason):
    cp = completion_server
    cp.status, cp.result = 409, {"detail": {"reason": reason}}
    error = TransientStoreError if reason in {"lock_busy", "lineage_conflict"} else AuthorityRefusal
    with pytest.raises(error) as caught:
        cp.repo.ack(credential=credential(), producer_id="p", claim_id=UUID)
    assert caught.value.reason == reason


def test_read_only_refuses_every_mutation_without_http(completion_server):
    cp = completion_server
    from persistence.aurora._base import Context
    from persistence.aurora._completions import AuroraCompletions
    repo = AuroraCompletions(Context(cp.backend.transport, cp.scope, True))
    enrollment = TerminalEnrollment("c", "j", UUID, UUID, 0, None)
    calls = [
        lambda: repo.register_owner(session_id="s", runtime_id="r", expected_revision=0,
                                    expected_generation=0, expected_incarnation=None),
        lambda: repo.renew_owner(credential=credential()),
        lambda: repo.release_owner(credential=credential()),
        lambda: repo.admit(session_id="s", producer_id="p", payload={}),
        lambda: repo.claim(credential=credential(), producer_id="p", claim_id=UUID),
        lambda: repo.ack(credential=credential(), producer_id="p", claim_id=UUID),
        lambda: repo.enroll_terminal(enrollment=enrollment),
        lambda: repo.reconcile_terminal(enrollment=enrollment, receipt_id="r", payload=TerminalPayload("ran", "ok")),
    ]
    for call in calls:
        with pytest.raises(PermanentStoreError, match="read-only"):
            call()
    assert cp.calls == []


@pytest.mark.parametrize("value", [float("nan"), float("inf"), object()])
def test_invalid_payload_refuses_before_http(completion_server, value):
    cp = completion_server
    with pytest.raises(AuthorityRefusal) as caught:
        cp.repo.admit(session_id="s", producer_id="p", payload={"value": value})
    assert caught.value.reason == "invalid_payload"
    assert cp.calls == []


@pytest.mark.parametrize("state,payload", [("acked", {}), ("acked", None), ("claimed", None)])
def test_claim_never_exposes_malformed_or_acked_payload(completion_server, state, payload):
    cp = completion_server
    cp.result = dict(receipt=RECEIPT, state=state, claim_id=UUID, payload=payload)
    with pytest.raises(PermanentStoreError):
        cp.repo.claim(credential=credential(), producer_id="p", claim_id=UUID)


def test_legacy_transport_clients_need_no_headers_keyword():
    class Client:
        def request(self, method, path, *, query, body):
            return {"ok": True}
    assert AuroraTransport(Client()).request("GET", "/v1/test") == {"ok": True}


@pytest.mark.parametrize("kind", ["sqlite", "in_memory"])
def test_local_completion_repository_is_explicitly_unsupported(tmp_path, kind):
    from tests._fixtures.persistence_sqlite import SQLiteBackend
    from tests.contracts._reference import InMemoryBackend
    backend = (SQLiteBackend({str(tmp_path): tmp_path / "state.db"})
               if kind == "sqlite" else InMemoryBackend())
    try:
        store = backend.open(ProfileScope(tmp_path, "work"))
        assert isinstance(store.completions, CompletionRepository)
        for name in ("capabilities", "get_owner", "register_owner", "renew_owner", "release_owner", "admit", "get",
                     "pending", "claim", "ack", "enroll_terminal", "reconcile_terminal", "get_receipt",
                     "card_snapshot", "attach_current_run", "current_run_attachment", "transfer_current_run"):
            with pytest.raises(CapabilityUnsupported, match=f"{kind}:completions"):
                method = getattr(store.completions, name)
                kwargs = {key: None for key, param in inspect.signature(method).parameters.items()
                          if param.default is inspect.Parameter.empty}
                method(**kwargs)
        assert not (tmp_path / "state.db").exists()
    finally:
        backend.close()