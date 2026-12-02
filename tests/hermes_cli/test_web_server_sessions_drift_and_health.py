"""Tests for schema-drift warning deduplication and /api/health handshake metadata."""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import hermes_state
import hermes_state_reconcile
from hermes_cli import config as hermes_config
from hermes_cli import web_server_sessions
from hermes_cli.version_info import API_PROTOCOL_VERSION, VersionInfo
from hermes_cli.web_routers import status as status_router


def test_sqlite_schema_drift_warning_is_deduplicated_and_rearms_on_recovery(monkeypatch, tmp_path, caplog):
    db_path = tmp_path / "state.db"
    db_path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 64)
    web_server_sessions._clear_schema_drift_warning(db_path)

    state = {"fail": True}

    class _FakeConn:
        def execute(self, statement):
            if state["fail"]:
                raise sqlite3.OperationalError("no such column: foo")
            return self

        def fetchone(self):
            return (1,)

    class _FakeSessionDB:
        def __init__(self, *, db_path, read_only=True):
            self._conn = _FakeConn()

        def close(self):
            return None

    monkeypatch.setattr(hermes_state, "SessionDB", _FakeSessionDB)
    monkeypatch.setattr(hermes_state_reconcile, "is_declarative_drift_error", lambda exc: True)

    def _fail_reconcile(_path):
        raise hermes_state_reconcile.DeclarativeDriftError("owned by gateway; missing column foo")

    monkeypatch.setattr(hermes_state_reconcile, "reconcile_drift_for_browse", _fail_reconcile)
    monkeypatch.setattr(web_server_sessions, "_probe_key", lambda *a, **k: None)

    with caplog.at_level(logging.WARNING, logger="hermes_cli.web_server"):
        for _ in range(5):
            with pytest.raises(HTTPException) as exc_info:
                web_server_sessions._open_session_db_at_path(db_path, read_only=True)
            assert exc_info.value.status_code == 503

        drift_warnings = [r for r in caplog.records if "behind SCHEMA_SQL" in r.getMessage()]
        assert len(drift_warnings) == 1

        # Once a read succeeds, the latch clears so a future regression warns again.
        state["fail"] = False
        db = web_server_sessions._open_session_db_at_path(db_path, read_only=True)
        db.close()
        assert not any(k[0] == str(db_path) for k in web_server_sessions._WARNED_SCHEMA_DRIFT)

        state["fail"] = True
        with pytest.raises(HTTPException) as exc_info:
            web_server_sessions._open_session_db_at_path(db_path, read_only=True)
        assert exc_info.value.status_code == 503

    drift_warnings = [r for r in caplog.records if "behind SCHEMA_SQL" in r.getMessage()]
    assert len(drift_warnings) == 2


def test_health_endpoint_exposes_in_memory_handshake_and_respects_auth_required(monkeypatch):
    fake_info = VersionInfo(
        base_version="0.99.0",
        derived_version="0.99.0+3.gdeadbeef",
        distance=3,
        commit="deadbeefcafebabe",
        branch="main",
        source="git",
    )
    monkeypatch.setattr(status_router, "get_version_info", lambda: fake_info)
    # /api/health must stay strictly in-memory and never read config.yaml from disk.
    monkeypatch.setattr(
        hermes_config,
        "load_config_readonly",
        lambda *a, **k: pytest.fail("/api/health must not call load_config_readonly"),
    )

    app = FastAPI()
    app.state.auth_required = False
    monkeypatch.setattr(status_router, "app", app)
    app.include_router(status_router.router)

    client = TestClient(app)
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["version"] == "0.99.0"
    assert data["commit"] == "deadbeefcafebabe"
    assert data["git_branch"] == "main"
    assert data["git_sha"] == "deadbeefcafebabe"
    assert data["api_protocol_version"] == API_PROTOCOL_VERSION
    assert data["auth_required"] is False
    assert "thread_lanes" in data

    # When auth is required, unauthenticated /api/health omits git_branch.
    app.state.auth_required = True
    resp_auth = client.get("/api/health")
    assert resp_auth.status_code == 200
    data_auth = resp_auth.json()
    assert data_auth["git_branch"] is None
    assert data_auth["api_protocol_version"] == API_PROTOCOL_VERSION
    assert data_auth["auth_required"] is True


def test_desktop_and_backend_api_protocol_version_match():
    ts_path = Path(__file__).resolve().parents[2] / "apps" / "desktop" / "src" / "lib" / "protocol-handshake.ts"
    match = re.search(r"export const EXPECTED_API_PROTOCOL_VERSION\s*=\s*(\d+)", ts_path.read_text(encoding="utf-8"))
    assert match is not None
    assert int(match.group(1)) == API_PROTOCOL_VERSION
