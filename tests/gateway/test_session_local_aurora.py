"""Gateway local-session creation, restore, title lookup, and idle-end under HERMES_AURORA_PRIMARY=1."""
from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from gateway.config import Platform
from gateway.session import SessionEntry, SessionSource
from gateway.session_authority import SessionAuthority
from gateway.session_contract import SessionActor
from gateway.session_local_migration import resolve_local_target
from gateway.session_local_recovery import local_receipt_ids, restore_local_session
from gateway.session_local_title import resolve_titled_session
from gateway.session_policy import build_policy
from hermes_cli import aurora_sessions
from hermes_state import SessionDB
from hermes_state_keys import local_identity
from hermes_state_local import POLICY_PREFIX, commit_local_session, end_idle_local_session, local_receipt
from hermes_state_mutation_retirement import RETIRED_PREFIX
from hermes_state_runtime import RuntimeStoreError, admit_session_input, begin_runtime_epoch
from tests.hermes_cli._fake_aurora_cp import _FakeControlPlane


@pytest.fixture
def aurora_env(monkeypatch):
    cp = _FakeControlPlane()
    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    yield cp
    aurora_sessions.set_http_client_for_tests(None)
    client.close()


class _FakeSessionStore:
    def __init__(self):
        import threading
        self._lock = threading.Lock()
        self._entries = {}

    def _ensure_loaded_locked(self):
        return None

    def _entry_locked(self, route):
        return self._entries.get(route)

    @staticmethod
    def _generate_session_key(source):
        prof = getattr(source, "profile", None) or "main"
        return f"agent:{prof}:local:dm:{source.chat_id}"


class _TrackedReceipt(dict):
    pass


def _make_receipt(profile_id: str, principal_id: str, request_id: str, *, cwd: str, model: str = "gemini-4-neon"):
    sid = local_identity(profile_id, principal_id, request_id)
    source = SessionSource(platform=Platform.LOCAL, chat_id=sid, user_id=principal_id, chat_type="dm")
    route = _FakeSessionStore._generate_session_key(source)
    entry = SessionEntry(
        session_key=route,
        session_id=sid,
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        updated_at=datetime(2026, 12, 1, tzinfo=UTC),
        origin=source,
    )
    policy = build_policy(
        {"source": "cli", "cwd": cwd, "model": model, "provider": "gemini"},
        {},
        client_local=True,
    )
    return {
        "profile_id": profile_id,
        "principal_id": principal_id,
        "request_id": request_id,
        "session_id": sid,
        "route": route,
        "entry": entry.to_dict(),
        "policy": asdict(policy),
        "lineage": [sid],
    }


def _authority(db, profile_id="owned"):
    epoch = begin_runtime_epoch(db, instance_id="inst-1")
    runner = SimpleNamespace(_draining=False, adapters={}, session_store=_FakeSessionStore())
    return SessionAuthority(runner, profile_id=profile_id, instance_id="inst-1", db=db, epoch=epoch)


def test_aurora_get_session_quotes_spaces_and_special_chars(monkeypatch):
    raw_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        raw_paths.append(request.url.raw_path.decode("ascii"))
        return httpx.Response(404, json={"detail": "not found"})

    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(handler))
    aurora_sessions.set_http_client_for_tests(client)
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    try:
        assert aurora_sessions.get_session("Paintbot PW Neural Autoresearch") is None
        assert aurora_sessions.get_session("foo/bar?baz=1#frag") is None
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        client.close()
    assert raw_paths == [
        "/v1/sessions/Paintbot%20PW%20Neural%20Autoresearch",
        "/v1/sessions/foo%2Fbar%3Fbaz%3D1%23frag",
    ]


def test_commit_restore_resolve_and_end_local_session_under_aurora_primary(aurora_env, tmp_path):
    cp = aurora_env
    db = SessionDB(db_path=tmp_path / "unused-state.db")
    assert db._aurora_primary is True
    assert not (tmp_path / "unused-state.db").exists()

    authority = _authority(db)
    actor = SessionActor("human", "owned", frozenset({"session:create", "session:read", "session:control"}), "cli")
    receipt = _TrackedReceipt(_make_receipt("owned", "human", "req-1", cwd=str(tmp_path)))
    sid = receipt["session_id"]

    events = []

    class _Hook:
        def read(self): events.append("read")
        def publish(self): events.append("publish")
        def withdraw(self): events.append("withdraw")

    receipt.on_create = _Hook()

    # Commit succeeds without hitting _AuroraNullConn.in_transaction refusal, publishing on_create once.
    committed = commit_local_session(db, epoch=authority.epoch, receipt=receipt)
    assert committed["session_id"] == sid
    assert events == ["read", "publish"]
    assert sid in cp.sessions
    assert cp.sessions[sid]["model"] == "gemini-4-neon"
    assert receipt["route"] in db.load_gateway_routing_entries(scope="")

    # Exact retry is idempotent (no second publish); mismatched retry refuses with invalid_params.
    events.clear()
    assert commit_local_session(db, epoch=authority.epoch, receipt=receipt)["session_id"] == sid
    assert events == ["read"]
    mismatched = _make_receipt("owned", "human", "req-1", cwd=str(tmp_path), model="claude-opus-5-5")
    with pytest.raises(RuntimeStoreError, match="invalid_params"):
        commit_local_session(db, epoch=authority.epoch, receipt=mismatched)

    # Receipt loads and restores cleanly into the live authority.
    assert local_receipt(db, sid)["session_id"] == sid
    assert sid in local_receipt_ids(authority)
    ref = restore_local_session(authority, sid)
    assert ref.session_id == sid
    assert sid in authority.sessions

    # Titled lookup with spaces resolves missing cleanly and resolves once titled.
    assert resolve_titled_session(authority, actor, "Paintbot PW Neural Autoresearch", missing_ok=True) is None
    db.set_session_title(sid, "Paintbot PW Neural Autoresearch")
    resolved = resolve_titled_session(authority, actor, "Paintbot PW Neural Autoresearch")
    assert resolved.session_id == sid
    assert resolve_local_target(authority, actor, sid).session_id == sid

    # Active admission blocks idle end; idle session ends cleanly in Aurora.
    admit_session_input(
        db,
        epoch=authority.epoch,
        session_id=sid,
        principal_id="human",
        request_id="adm-1",
        payload={"text": "hello", "source": "cli"},
    )
    assert end_idle_local_session(db, epoch=authority.epoch, session_id=sid, target_id=sid, reason="idle") == 0
    for adm in cp.admissions.values():
        adm["status"] = "terminal"
    assert end_idle_local_session(db, epoch=authority.epoch, session_id=sid, target_id=sid, reason="idle") == 1
    assert cp.sessions[sid]["ended_at"] is not None
    # Already ended -> idempotent 0.
    assert end_idle_local_session(db, epoch=authority.epoch, session_id=sid, target_id=sid, reason="idle") == 0


def test_commit_local_session_aurora_refuses_legacy_retired_duplicate_and_rolls_back_mid_failure(
    aurora_env, tmp_path, monkeypatch,
):
    cp = aurora_env
    db = SessionDB(db_path=tmp_path / "unused-state.db")
    authority = _authority(db)

    # Legacy adoption receipt is refused fail-closed before mutating Aurora or routing.
    db.create_session("legacy-1", source="desktop", model="claude-opus-5-5")
    legacy = _make_receipt("owned", "human", "req-legacy", cwd=str(tmp_path))
    legacy["session_id"] = "legacy-1"
    legacy["legacy_session_id"] = "legacy-1"
    with pytest.raises(RuntimeStoreError, match="storage_unavailable"):
        commit_local_session(db, epoch=authority.epoch, receipt=legacy)
    assert cp.sessions["legacy-1"]["source"] == "desktop"
    assert legacy["route"] not in db.load_gateway_routing_entries(scope="")

    # Retired session id refuses with not_found.
    retired = _make_receipt("owned", "human", "req-retired", cwd=str(tmp_path))
    db.set_meta(RETIRED_PREFIX + retired["session_id"], "1")
    with pytest.raises(RuntimeStoreError, match="not_found"):
        commit_local_session(db, epoch=authority.epoch, receipt=retired)

    # Pre-existing session row without receipt refuses with storage_unavailable and withdraws on_create.
    dup = _make_receipt("owned", "human", "req-dup", cwd=str(tmp_path))
    db.create_session(dup["session_id"], source="cli")

    events = []

    class _Hook:
        def read(self): events.append("read")
        def publish(self): events.append("publish")
        def withdraw(self): events.append("withdraw")

    tracked = _TrackedReceipt(dup)
    tracked.on_create = _Hook()
    with pytest.raises(RuntimeStoreError, match="storage_unavailable"):
        commit_local_session(db, epoch=authority.epoch, receipt=tracked)
    assert events == ["read", "withdraw"]

    # Duplicate route refuses with admission_conflict.
    dup_route = _make_receipt("owned", "human", "req-route", cwd=str(tmp_path))
    db.save_gateway_routing_entry(dup_route["route"], json.dumps(dup_route["entry"]), scope="")
    with pytest.raises(RuntimeStoreError, match="admission_conflict"):
        commit_local_session(db, epoch=authority.epoch, receipt=dup_route)

    # Mid-commit routing failure rolls back the newly inserted Aurora session so an exact retry succeeds.
    flaky = _TrackedReceipt(_make_receipt("owned", "human", "req-flaky", cwd=str(tmp_path)))
    flaky_events = []

    class _FlakyHook:
        def read(self): flaky_events.append("read")
        def publish(self): flaky_events.append("publish")
        def withdraw(self): flaky_events.append("withdraw")

    flaky.on_create = _FlakyHook()
    orig_save = db.save_gateway_routing_entry
    attempts = {"n": 0}

    def _fail_once(route, entry_json, *, scope="", patience_s=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise aurora_sessions.AuroraSessionsError("transient 503")
        return orig_save(route, entry_json, scope=scope, patience_s=patience_s)

    monkeypatch.setattr(db, "save_gateway_routing_entry", _fail_once)
    with pytest.raises(aurora_sessions.AuroraSessionsError, match="transient 503"):
        commit_local_session(db, epoch=authority.epoch, receipt=flaky)
    assert flaky["session_id"] not in cp.sessions
    assert db.get_meta(POLICY_PREFIX + flaky["session_id"]) is None
    assert flaky_events == ["read", "withdraw"]

    flaky_events.clear()
    committed = commit_local_session(db, epoch=authority.epoch, receipt=flaky)
    assert committed["session_id"] == flaky["session_id"]
    assert flaky["session_id"] in cp.sessions
    assert flaky_events == ["read", "publish"]


def test_resolve_local_target_aurora_enforces_lineage_and_end_idle_handles_404(aurora_env, tmp_path, monkeypatch):
    db = SessionDB(db_path=tmp_path / "unused-state.db")
    authority = _authority(db)
    actor = SessionActor("human", "owned", frozenset({"session:create", "session:read", "session:control"}), "cli")

    receipt = _make_receipt("owned", "human", "req-lineage", cwd=str(tmp_path))
    sid = receipt["session_id"]
    commit_local_session(db, epoch=authority.epoch, receipt=receipt)

    # A row with copied chat_id=sid that is NOT in the receipt lineage must be refused.
    db.create_session("forged-child", source="cli", chat_id=sid, user_id="human")
    with pytest.raises(RuntimeStoreError, match="storage_unavailable"):
        resolve_local_target(authority, actor, "forged-child")

    # A legitimate child present in receipt["lineage"] passes _aurora_local_bound.
    from gateway.session_local_migration import _aurora_local_bound
    db.create_session("valid-child", source="cli", chat_id=sid, user_id="human")
    updated = dict(receipt, lineage=[sid, "valid-child"])
    db.set_meta(POLICY_PREFIX + sid, json.dumps(updated))
    assert _aurora_local_bound(db, db.get_session("valid-child"), "valid-child") is True

    # end_idle_local_session returns 0 cleanly when Aurora admissions returns 404 not_found.
    def _raise_404(*_a, **_k):
        raise aurora_sessions.AuroraRuntimeRefusal("not_found", detail="deleted")

    monkeypatch.setattr("hermes_state_runtime.list_session_admissions", _raise_404)
    assert end_idle_local_session(db, epoch=authority.epoch, session_id=sid, target_id=sid, reason="idle") == 0
