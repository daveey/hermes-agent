"""Compression writes require atomic existing-only control-plane semantics.

These are client/HTTP contract tests; the CP repository owns real Postgres
transaction/concurrency coverage for /compression-state.
"""
from __future__ import annotations

import json
import threading

import httpx
import pytest

from hermes_cli import aurora_sessions
from hermes_state import SessionDB
from tests.hermes_cli import test_aurora_sessions as session_tests
from tests.hermes_state import test_aurora_fidelity as fidelity_tests

fake_cp = session_tests.fake_cp
primary = fidelity_tests._primary_fixture


@pytest.mark.parametrize("field,value", [
    ("compression_fallback_streak", 2),
    ("compression_ineffective_count", 3),
    ("compression_recovery_deadline", 123.5),
    ("compression_overload_streak", 4),
])
def test_setter_updates_existing_but_never_recreates_deleted(primary, field, value):
    db, cp = primary
    setter = getattr(db, f"set_{field}")
    getter = getattr(db, f"get_{field}")
    setter("fidelity", value)
    assert getter("fidelity") == value
    assert db.get_session("fidelity")["chat_id"] == "42"
    assert db.delete_session("fidelity")
    cp.requests.clear()
    setter("fidelity", value)
    assert db.get_session("fidelity") is None
    writes = [(m, p, b) for m, p, b in cp.requests if m != "GET"]
    assert writes == [("PATCH", "/v1/sessions/fidelity/compression-state", {
        "values": {field: value}, "merge_max": [],
    })]


def test_cooldown_max_is_server_side_across_instances(primary, monkeypatch):
    db, cp = primary
    other = SessionDB(db.db_path)
    client = aurora_sessions._get_client()
    original = client.send
    paused = threading.Event()
    committed = threading.Event()
    errors = []

    def send(request, **kwargs):
        body = json.loads(request.content) if request.content else {}
        values = body.get("values", body.get("metadata", {}))
        if values.get("compression_failure_cooldown_until") == 100:
            paused.set()
            assert committed.wait(5)
        return original(request, **kwargs)

    monkeypatch.setattr(client, "send", send)

    def shorter_writer():
        try:
            other.record_compression_failure_cooldown("fidelity", 100, "short")
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=shorter_writer)
    thread.start()
    try:
        assert paused.wait(5)
        db.record_compression_failure_cooldown("fidelity", 1000, "long")
        committed.set()
        thread.join(5)
        assert not thread.is_alive()
        assert not errors
        assert db.get_compression_failure_cooldown_row("fidelity") == {
            "session_exists": True, "cooldown_until": 1000, "error": "short",
        }
        requests = [b for m, p, b in cp.requests if m == "PATCH" and p.endswith("/compression-state")]
        assert len(requests) == 2
        assert all(b["merge_max"] == ["compression_failure_cooldown_until"] for b in requests)
    finally:
        committed.set()
        thread.join(5)
        other.close()


@pytest.mark.parametrize("operation", ["setter", "record", "restore", "clear"])
def test_delete_immediately_before_write_does_not_resurrect(primary, monkeypatch, operation):
    db, cp = primary
    client = aurora_sessions._get_client()
    original = client.send

    def send(request, **kwargs):
        if request.method in ("PUT", "PATCH"):
            cp.sessions.pop("fidelity", None)
        return original(request, **kwargs)

    monkeypatch.setattr(client, "send", send)
    if operation == "setter":
        db.set_compression_fallback_streak("fidelity", 1)
    elif operation == "record":
        db.record_compression_failure_cooldown("fidelity", 1000, "error")
    elif operation == "restore":
        db.restore_compression_failure_cooldown_row("fidelity", {
            "session_exists": True, "cooldown_until": 1, "error": "old",
        })
    else:
        db.clear_compression_failure_cooldown("fidelity")
    assert db.get_session("fidelity") is None


def test_restore_overwrites_and_clear_preserves_other_metadata(primary):
    db, _ = primary
    db.record_compression_failure_cooldown("fidelity", 1000, "long")
    snapshot = {"session_exists": True, "cooldown_until": 1, "error": "old"}
    db.restore_compression_failure_cooldown_row("fidelity", snapshot)
    assert db.get_compression_failure_cooldown_row("fidelity") == snapshot
    db.clear_compression_failure_cooldown("fidelity")
    assert db.get_compression_failure_cooldown_row("fidelity") == {
        "session_exists": True, "cooldown_until": None, "error": None,
    }
    assert db.get_session("fidelity")["chat_id"] == "42"


def test_restore_verifies_server_write(primary, monkeypatch):
    db, cp = primary
    monkeypatch.setattr(cp, "_handle_compression_state", lambda *args: httpx.Response(
        200, json={"updated": True, "session": cp.sessions["fidelity"]}))
    with pytest.raises(RuntimeError, match="rollback verification failed"):
        db.restore_compression_failure_cooldown_row("fidelity", {
            "session_exists": True, "cooldown_until": 100, "error": "old",
        })


@pytest.mark.parametrize("status,body", [
    (404, {"detail": "Not Found"}),
    (503, {"detail": "unavailable"}),
    (200, {"updated": "false"}),
    (200, []),
    (200, {}),
])
def test_unsupported_or_failed_endpoint_never_falls_back(primary, monkeypatch, status, body):
    db, cp = primary
    cp.requests.clear()
    monkeypatch.setattr(cp, "_handle_compression_state", lambda *args: httpx.Response(status, json=body))
    with pytest.raises((aurora_sessions.AuroraRuntimeRefusal, aurora_sessions.AuroraSessionsError)):
        db.set_compression_fallback_streak("fidelity", 2)
    assert [(m, p) for m, p, _ in cp.requests] == [
        ("PATCH", "/v1/sessions/fidelity/compression-state"),
    ]
