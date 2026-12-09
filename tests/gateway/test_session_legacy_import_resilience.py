"""Tests for legacy sessions.json import resilience and fail-closed route_retired handling."""

from __future__ import annotations

import json
import logging
import types
from contextlib import contextmanager

from gateway.config import GatewayConfig
from gateway.session import SessionStore
from tests._fixtures.persistence_sqlite.gateway.routing import SQLiteRoutingRepository


def _valid_entry(session_key: str, session_id: str) -> dict:
    return {
        "session_key": session_key,
        "session_id": session_id,
        "created_at": "2026-10-10T21:31:00.011510",
        "updated_at": "2026-10-10T21:31:00.011510",
        "display_name": "test",
        "platform": "local",
        "chat_type": "dm",
        "metadata": {},
        "origin": {
            "platform": "local",
            "chat_id": session_id,
            "chat_type": "dm",
        },
    }


def test_route_retired_fails_closed_on_none_fetchone():
    class _NoneCursor:
        def fetchone(self):
            return None

    class _FakeConn:
        def execute(self, _sql, _params=()):
            return _NoneCursor()

    class _FakeHolder:
        @contextmanager
        def _read_ctx(self):
            yield _FakeConn()

    class _FakeStore:
        def holder(self):
            return _FakeHolder()

    repo = SQLiteRoutingRepository(_FakeStore())
    assert repo.route_retired("agent:main:local:dm:s1", '{"session_id":"s1"}') is True


def test_import_legacy_sessions_json_fails_closed_on_route_retired_errors(tmp_path, monkeypatch, caplog):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    payload = {
        "_README": "sentinel",
        **{
            f"agent:main:local:dm:s{i}": _valid_entry(f"agent:main:local:dm:s{i}", f"s{i}")
            for i in range(10)
        },
    }
    (sessions_dir / "sessions.json").write_text(json.dumps(payload), encoding="utf-8")

    store = SessionStore(sessions_dir=sessions_dir, config=GatewayConfig())
    store._entries = {}
    calls = {"n": 0}

    def _broken_route_retired(_key: str, _entry_json: str) -> bool:
        calls["n"] += 1
        raise TypeError("'NoneType' object is not subscriptable")

    fake_persistence = types.SimpleNamespace(
        routing=types.SimpleNamespace(route_retired=_broken_route_retired)
    )
    monkeypatch.setattr(SessionStore, "_routing_persistence", property(lambda self: fake_persistence))

    with caplog.at_level(logging.WARNING, logger="gateway.session"):
        store._import_legacy_sessions_json(db_had_entries=True)

    assert store._entries == {}
    assert calls["n"] == 1
    assert not [r for r in caplog.records if "Skipping invalid session entry" in r.getMessage()]
    assert len([r for r in caplog.records if "route_retired check failed" in r.getMessage()]) == 1


def test_import_legacy_sessions_json_caps_and_deduplicates_invalid_entry_warnings(tmp_path, monkeypatch, caplog):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    payload = {f"agent:main:local:dm:bad{i}": None for i in range(25)}
    payload["agent:main:local:dm:good"] = _valid_entry("agent:main:local:dm:good", "good")
    (sessions_dir / "sessions.json").write_text(json.dumps(payload), encoding="utf-8")

    store = SessionStore(sessions_dir=sessions_dir, config=GatewayConfig())
    store._entries = {}
    monkeypatch.setattr(SessionStore, "_routing_persistence", property(lambda self: None))

    with caplog.at_level(logging.WARNING, logger="gateway.session"):
        store._import_legacy_sessions_json(db_had_entries=False)
        store._import_legacy_sessions_json(db_had_entries=False)

    assert "agent:main:local:dm:good" in store._entries
    per_entry = [r for r in caplog.records if "Skipping invalid session entry" in r.getMessage()]
    summaries = [r for r in caplog.records if "suppressed" in r.getMessage()]
    assert len(per_entry) == 5
    assert len(summaries) == 1
    assert "20 additional" in summaries[0].getMessage()
