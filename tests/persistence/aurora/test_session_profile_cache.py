"""Tests for profile-agnostic GET /v1/sessions/{id} and cross-profile cache in AuroraSessions."""
from __future__ import annotations

from types import SimpleNamespace

from persistence.aurora._sessions import AuroraSessions, _clear_session_profile_cache
from persistence.conversation.sessions import SessionId


class _CountingTransport:
    def __init__(self, rows: dict[str, dict]):
        self.base_url = f"http://127.0.0.1:19{id(self) % 1000}"
        self.rows = rows
        self.calls: list[tuple[str, str, dict | None]] = []

    def request(self, method: str, path: str, *, query=None, body=None, entity_id=None):
        self.calls.append((method, path, query))
        if method == "GET" and path.startswith("/v1/sessions/"):
            sid = path.split("/v1/sessions/", 1)[1]
            row = self.rows.get(sid)
            if row is None:
                return None
            if query and query.get("profile_name") and row.get("profile_name") != query["profile_name"]:
                return None
            return {"session": dict(row), "lineage_ids": [sid]}
        if method == "DELETE" and path.startswith("/v1/sessions/"):
            sid = path.split("/v1/sessions/", 1)[1]
            self.rows.pop(sid, None)
            return {}
        return {}


def _repo(transport: _CountingTransport, profile: str) -> AuroraSessions:
    ctx = SimpleNamespace(transport=transport, profile=profile, require_writable=lambda: None, sync_pending_turn_lease=lambda sid: None)
    return AuroraSessions(ctx)


def test_cross_profile_probe_avoids_404_fanout():
    _clear_session_profile_cache()
    transport = _CountingTransport({
        "local-abc": {"id": "local-abc", "profile_name": "default", "source": "cli"},
    })
    r_default = _repo(transport, "default")
    r_coach = _repo(transport, "coach")
    r_feedback = _repo(transport, "feedback")
    r_paintbot = _repo(transport, "paintbot-researcher")

    # First lookup from non-owning profile fetches once (profile-agnostic), learns owner='default', returns None
    assert r_coach._fetch(SessionId("local-abc")) is None
    assert len(transport.calls) == 1
    assert transport.calls[0] == ("GET", "/v1/sessions/local-abc", None)

    # Subsequent probes from other non-owning profiles hit memory -> ZERO HTTP requests
    assert r_feedback._fetch(SessionId("local-abc")) is None
    assert r_paintbot._fetch(SessionId("local-abc")) is None
    assert len(transport.calls) == 1

    # Owning profile still fetches fresh data
    found = r_default._fetch(SessionId("local-abc"))
    assert found is not None and found[0]["id"] == "local-abc"
    assert len(transport.calls) == 2


def test_missing_session_is_not_negatively_cached():
    _clear_session_profile_cache()
    transport = _CountingTransport({})
    r_default = _repo(transport, "default")
    assert r_default._fetch(SessionId("local-new")) is None
    # Creating the session out-of-band (e.g. via _lineage.py PUT) must be immediately visible
    transport.rows["local-new"] = {"id": "local-new", "profile_name": "default", "source": "cli"}
    found = r_default._fetch(SessionId("local-new"))
    assert found is not None and found[0]["id"] == "local-new"
