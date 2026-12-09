"""Retained legacy-label boot protocol; physical public boot is qualified separately.

The loopback fake deliberately implements the historical label-only server. It
is not an oracle for physical-owner readiness or the public backend selector.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

import persistence_assembly as assembly
from gateway.session_authority import initialize_session_authority
from persistence.conversation.messages import NewMessage, TranscriptRead, TranscriptView
from persistence.conversation.sessions import NewSession


class _FullGatewayCP:
    """Minimal stateful loopback HTTP control plane for gateway authority boot + dashboard reads."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}
        self.messages: dict[str, list[dict]] = {}
        self.admissions: list[dict] = []
        self.epochs: dict[str, int] = {}
        self.calls: list[tuple[str, str]] = []

    def handler_cls(self):
        cp = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def _send(self, code: int, body: dict):
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

            def do_GET(self):
                parts = urlsplit(self.path)
                path = parts.path
                qs = {k: v[0] for k, v in parse_qs(parts.query).items()}
                cp.calls.append(("GET", path))
                if path == "/v1/sessions":
                    prof = qs.get("profile_name")
                    limit = int(qs.get("limit") or 50)
                    rows = [s for s in cp.sessions.values() if not prof or s.get("profile_name") == prof]
                    self._send(200, {"sessions": rows[:limit], "total": len(rows)})
                elif path == "/v1/sessions/search":
                    q = (qs.get("q") or "").lower()
                    hits = []
                    for sid, msgs in cp.messages.items():
                        for m in msgs:
                            if q in str(m.get("content") or "").lower():
                                hits.append({
                                    "session_id": sid,
                                    "message_id": m["id"],
                                    "role": m["role"],
                                    "snippet": str(m.get("content") or "")[:80],
                                })
                    self._send(200, {"results": hits, "total": len(hits)})
                elif path == "/v1/runtime/admissions":
                    self._send(200, {"admissions": list(cp.admissions), "has_more": False, "next_after_seq": None})
                elif path == "/v1/runtime/epochs/latest":
                    prof = qs.get("profile_name") or "default"
                    self._send(200, {"epoch": cp.epochs.get(prof, 0), "profile_name": prof})
                elif path == "/v1/usage/totals":
                    self._send(200, {"input_tokens": 0, "output_tokens": 0, "sessions": len(cp.sessions)})
                elif path.startswith("/v1/sessions/") and path.endswith("/messages"):
                    sid = unquote(path[len("/v1/sessions/"):-len("/messages")])
                    self._send(200, {"messages": list(cp.messages.get(sid, [])), "has_more": False})
                elif path.startswith("/v1/sessions/"):
                    sid = unquote(path[len("/v1/sessions/"):])
                    s = cp.sessions.get(sid)
                    if not s:
                        self._send(404, {"detail": "not found"})
                    else:
                        self._send(200, {"session": s, "lineage": [sid]})
                else:
                    self._send(404, {"detail": f"unhandled GET {path}"})

            def do_POST(self):
                parts = urlsplit(self.path)
                path = parts.path
                body = self._read_json()
                cp.calls.append(("POST", path))
                if path == "/v1/runtime/epochs":
                    prof = body.get("profile_name") or "default"
                    cp.epochs[prof] = cp.epochs.get(prof, 0) + 1
                    self._send(200, {"epoch": cp.epochs[prof], "profile_name": prof})
                elif path == "/v1/runtime/recover":
                    self._send(200, {"recovered": 0, "admissions": []})
                elif path.startswith("/v1/sessions/") and path.endswith("/messages"):
                    sid = unquote(path[len("/v1/sessions/"):-len("/messages")])
                    if sid not in cp.sessions:
                        self._send(404, {"detail": "session not found"})
                        return
                    msgs = cp.messages.setdefault(sid, [])
                    mid = len(msgs) + 1
                    msg = {"id": mid, "session_id": sid, "role": body.get("role", "user"),
                           "content": body.get("content", ""), "created_at": time.time(),
                           "metadata": body.get("metadata") or {}}
                    msgs.append(msg)
                    self._send(201, {"message": msg})
                else:
                    self._send(404, {"detail": f"unhandled POST {path}"})

            def do_PUT(self):
                parts = urlsplit(self.path)
                path = parts.path
                body = self._read_json()
                cp.calls.append(("PUT", path))
                if path.startswith("/v1/sessions/"):
                    sid = unquote(path[len("/v1/sessions/"):])
                    now = time.time()
                    cp.sessions[sid] = {
                        "id": sid,
                        "profile_name": body.get("profile_name", "default"),
                        "source": body.get("source", "desktop"),
                        "title": body.get("title"),
                        "model": body.get("model"),
                        "cwd": body.get("cwd"),
                        "started_at": now,
                        "updated_at": now,
                        "metadata": body.get("metadata") or {},
                    }
                    self._send(200, {"session": cp.sessions[sid]})
                else:
                    self._send(404, {"detail": f"unhandled PUT {path}"})

        return Handler


@pytest.mark.asyncio
async def test_initialize_session_authority_legacy_label_protocol(tmp_path, monkeypatch):
    """Real initialize_session_authority + dashboard reads succeed on HERMES_AURORA_PRIMARY=1 with 0 state.db."""
    cp = _FullGatewayCP()
    server = ThreadingHTTPServer(("127.0.0.1", 0), cp.handler_cls())
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        home = tmp_path / "hermes-home"
        home.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
        monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
        monkeypatch.setenv("HERMES_AURORA_CP_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("HERMES_CP_API_TOKEN", "test-token")

        scope = assembly.profile_scope(home=home)
        from persistence.aurora import AuroraBackend
        from tests.persistence.aurora.legacy._local import LocalCoordination
        from tests.persistence.aurora.legacy_wire import label_store

        backend = AuroraBackend()
        local = LocalCoordination(home, read_only=False)
        store = label_store(backend, scope, local=local)
        try:
            # Minimal runner + session_store stubs matching gateway startup contract.
            session_store = SimpleNamespace(
                _lock=threading.Lock(),
                _scoped_persistence=lambda: store,
                list_sessions=list,
            )
            runner = SimpleNamespace(
                session_store=session_store,
                config=SimpleNamespace(multiplex_profiles=False),
            )
            monkeypatch.setattr("gateway.session_detached.watch_routes", lambda *a, **kw: None)
            monkeypatch.setattr("gateway.session_cron.bind_owner", lambda *a, **kw: None)

            authority = await initialize_session_authority(
                runner,
                profile_id=str(home),
                instance_id="hub-test-instance",
                persistence=store,
                register=True,
            )
            assert authority.epoch == 1
            assert runner.session_authority is authority

            # Verify live session create + message append + DISPLAY transcript + search + usage
            store.sessions.create(NewSession(session_id="sess-aurora-boot", source="desktop"))
            mid = store.messages.append("sess-aurora-boot", NewMessage(role="user", content="hello aurora hub"))
            assert mid == 1
            rows = store.messages.read_transcript("sess-aurora-boot", TranscriptRead(view=TranscriptView.DISPLAY))
            assert len(rows) == 1 and rows[0].content == "hello aurora hub"
            hits = store.search.search_messages("aurora hub")
            assert any(h.session_id == "sess-aurora-boot" for h in hits)
            totals = store.usage.usage_totals()
            assert totals is not None

            # Verify zero local state.db was ever created!
            assert not (home / "state.db").exists()
        finally:
            store.close()
            backend.close()
            assembly.close_all_stores()
    finally:
        server.shutdown()
        server.server_close()




def test_legacy_bindings_reserve_creates_matching_projection(tmp_path, monkeypatch):
    """AuroraBindings.reserve persists the session row in Aurora and enforces profile isolation."""
    from persistence.authority.bindings import NewSessionBinding, local_session_id
    from persistence.core.errors import AuthorityRefusal

    cp = _FullGatewayCP()
    server = ThreadingHTTPServer(("127.0.0.1", 0), cp.handler_cls())
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        home = tmp_path / "hermes-home"
        home.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
        monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
        monkeypatch.setenv("HERMES_AURORA_CP_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("HERMES_CP_API_TOKEN", "test-token")

        scope = assembly.profile_scope(home=home)
        from persistence.aurora import AuroraBackend
        from tests.persistence.aurora.legacy._local import LocalCoordination
        from tests.persistence.aurora.legacy_wire import label_store

        backend = AuroraBackend()
        local = LocalCoordination(home, read_only=False)
        store = label_store(backend, scope, local=local)
        try:
            sid = local_session_id("default", "uid:1000", "req-aurora-reserve-1")
            route = f"agent:main:local:dm:{sid}"
            entry = {
                "session_id": sid,
                "session_key": route,
                "created_at": "2026-12-03T03:00:00+00:00",
                "updated_at": "2026-12-03T03:00:00+00:00",
                "origin": {"chat_id": sid, "user_id": "uid:1000", "profile": "default"},
            }
            spec = NewSessionBinding(
                profile_id="default",
                principal_id="uid:1000",
                request_id="req-aurora-reserve-1",
                session_id=sid,
                route=route,
                entry=entry,
                policy={"source": "cli", "model": "claude-opus-5-5", "cwd": "/home/ubuntu/code/babybear", "request_json": "{}"},
                created_source="cli",
            )
            reserved = store.bindings.reserve(epoch=1, binding=spec, client_request={}, owner=None)
            assert reserved.created is True

            row = store.sessions.get(sid)
            assert row is not None
            assert (row.session_key, row.chat_id, row.user_id) == (route, sid, "uid:1000")
            assert row.model == "claude-opus-5-5"
            assert row.cwd == "/home/ubuntu/code/babybear"

            # Exact replay is idempotent and does not issue a duplicate PUT when the Aurora row exists.
            put_count = sum(1 for method, _ in cp.calls if method == "PUT")
            replay = store.bindings.reserve(epoch=1, binding=spec, client_request={}, owner=None)
            assert replay.created is False
            assert sum(1 for method, _ in cp.calls if method == "PUT") == put_count

            # Cross-profile collision is refused BEFORE writing to aurora-coordination.db.
            foreign_sid = local_session_id("default", "uid:1000", "req-foreign-profile")
            cp.sessions[foreign_sid] = {
                "id": foreign_sid,
                "profile_name": "other-profile",
                "source": "cli",
                "started_at": time.time(),
                "updated_at": time.time(),
                "metadata": {},
            }
            foreign_route = f"agent:main:local:dm:{foreign_sid}"
            foreign_spec = NewSessionBinding(
                profile_id="default",
                principal_id="uid:1000",
                request_id="req-foreign-profile",
                session_id=foreign_sid,
                route=foreign_route,
                entry={
                    "session_id": foreign_sid,
                    "session_key": foreign_route,
                    "created_at": "2026-12-03T03:00:00+00:00",
                    "updated_at": "2026-12-03T03:00:00+00:00",
                    "origin": {"chat_id": foreign_sid, "user_id": "uid:1000", "profile": "default"},
                },
                policy={"source": "cli", "model": "claude-opus-5-5", "cwd": "/tmp", "request_json": "{}"},
                created_source="cli",
            )
            with pytest.raises(AuthorityRefusal) as exc_info:
                store.bindings.reserve(epoch=1, binding=foreign_spec, client_request={}, owner=None)
            assert exc_info.value.reason == "permission_denied"
            assert foreign_sid not in store.bindings.local_session_ids()
            assert cp.sessions[foreign_sid]["profile_name"] == "other-profile"
        finally:
            store.close()
            backend.close()
            assembly.close_all_stores()
        assert scope.hermes_home_key not in assembly._shared
    finally:
        server.shutdown()
        server.server_close()