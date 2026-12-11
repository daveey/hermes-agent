"""Loopback control-plane wire contract, without a database or mocked client.

Shapes follow routes/sessions.py (UpsertSessionRequest, UpdateSessionRequest,
AppendMessageRequest and list_messages), not the legacy SQLite row dictionaries.
The extra routes in sessions_extra.py are deliberately not silently emulated:
unsupported capabilities must refuse before issuing HTTP.
"""

import copy
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from tests.persistence.aurora.conditional_peer import missing_conditional

from persistence import ProfileScope


STAMP = "2026-12-01T00:00:00+00:00"


def session_wire(sid, profile="default", **overrides):
    row = dict(id=sid, lineage_id=sid, parent_session_id=None, source="cli",
               profile_name=profile, title=None, model=None, cwd=None, git_branch=None,
               archived=False, pinned=False, hidden=False, muted=False,
               active_turn_state=None, active_turn_started_at=None, last_read_at=None,
               last_activity_at=STAMP, started_at=STAMP, ended_at=None,
               message_count=0, input_tokens=0, output_tokens=0, estimated_cost_usd=0.0,
               transcript_s3_key=None, state_version=1, metadata={}, preview="",
               end_reason=None, title_source=None, tool_call_count=0, git_repo_root=None,
               billing_provider=None, model_provider=None, created_source=None,
               outcome=None, runtime_revision=0, runtime_generation=0,
               transcript_revision=0, is_internal_child=False)
    row.update(overrides)
    return row


def _message_visible(row, *, include_inactive: bool, include_compacted: bool) -> bool:
    if include_inactive:
        return True
    meta = row.get("metadata") or {}
    if meta.get("active", True):
        return True
    return include_compacted and bool(meta.get("compacted", False))


def message_wire(mid, sid, **overrides):
    row = dict(id=mid, message_uid=f"uid-{mid}", session_id=sid, role="user",
               channel="chat", content=f"message {mid}", tool_name=None,
               tool_call_id=None, tool_calls=None, attachments=[], token_count=None,
               finish_reason=None, created_at=STAMP, metadata={})
    row.update(overrides)
    return row


@pytest.fixture
def control_plane(monkeypatch, tmp_path):
    state = SimpleNamespace(sessions={}, messages=[], calls=[], errors={}, lineage={},
                            response_overrides={}, session_wire=session_wire, message_wire=message_wire)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_json(self, status, body):
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def dispatch(self):
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length)) if length else None
            if missing_conditional(self, body, state):
                return
            method = self.command
            state.calls.append((method, url.path, query, copy.deepcopy(body)))
            key = (method, url.path)
            if key in state.errors:
                return self.send_json(*state.errors[key])
            if key in state.response_overrides:
                return self.send_json(200, state.response_overrides[key])
            if hasattr(state, 'physical'):
                result = state.physical.dispatch(method, url.path, body or {})
                if result is not None:
                    return self.send_json(*result)
            parts = [unquote(p) for p in url.path.strip("/").split("/")]
            if parts == ["v1", "sessions"] and method == "GET":
                return self.list_sessions(query)
            return self.session_route(parts, method, query, body)

        def list_sessions(self, query):
                rows = [r for r in state.sessions.values()
                        if r["profile_name"] == query.get("profile_name")]
                if query.get("title"):
                    rows = [r for r in rows if r["title"] == query["title"]]
                archived = query.get("archived", "exclude")
                if archived != "include":
                    rows = [r for r in rows if r["archived"] == (archived == "only")]
                if query.get("include_hidden", "false") != "true" and archived != "only":
                    rows = [r for r in rows if not r["hidden"]]
                if query.get("sources"):
                    rows = [r for r in rows if r["source"] in query["sources"].split(",")]
                if query.get("exclude_sources"):
                    rows = [r for r in rows if r["source"] not in query["exclude_sources"].split(",")]
                if "local_created_sources" in query:
                    allowed_cs = {s.strip() for s in query["local_created_sources"].split(",") if s.strip()}
                    rows = [
                        r for r in rows
                        if r["source"] != "local"
                        or ((r.get("created_source") or (r.get("metadata") or {}).get("created_source")) in allowed_cs
                            and (r.get("created_source") or (r.get("metadata") or {}).get("created_source")) not in (None, ""))
                    ]
                if query.get("cwd_prefix"):
                    rows = [r for r in rows if (r["cwd"] or "").startswith(query["cwd_prefix"])]
                rows = [r for r in rows if r["message_count"] >= int(query.get("min_messages", 0))]
                offset, limit = int(query.get("offset", 0)), int(query.get("limit", 100))
                return self.send_json(200, {"sessions": rows[offset:offset + limit], "total": len(rows)})

        def session_route(self, parts, method, query, body):
            if len(parts) < 3 or parts[:2] != ["v1", "sessions"]:
                return self.send_json(501, {"detail": "route not implemented by contract fixture"})
            sid = parts[2]
            row = state.sessions.get(sid)
            if len(parts) == 3:
                if method == "GET":
                    if row is None or (query.get("profile_name") and row["profile_name"] != query["profile_name"]):
                        return self.send_json(404, {"detail": f"Session {sid} not found"})
                    return self.send_json(200, {"session": row, "lineage_ids": state.lineage.get(sid, [sid])})
                if method == "PUT":
                    row = state.sessions.setdefault(sid, session_wire(sid))
                    for name, value in body.items():
                        if name == "metadata":
                            row[name].update(value)
                        else:
                            row[name] = value
                    return self.send_json(200, {"session": row})
                if method == "PATCH":
                    if row is None:
                        return self.send_json(404, {"detail": f"Session {sid} not found"})
                    for name, value in body.items():
                        if name == "metadata":
                            row[name].update(value)
                        elif name == "mark_read":
                            row["last_read_at"] = STAMP
                        else:
                            row[name] = value
                    return self.send_json(200, {"session": row})
            if parts[3:] == ["messages"]:
                if method == "POST":
                    if row is None:
                        return self.send_json(404, {"detail": f"Session {sid} not found"})
                    msg = message_wire(len(state.messages) + 1, sid)
                    msg.update({k: v for k, v in body.items()
                                if k not in ("auto_create_session", "profile_name", "source")})
                    state.messages.append(msg)
                    row["message_count"] += 1
                    return self.send_json(201, {"deduplicated": False, "message": msg})
                if method == "GET":
                    # Production can return rows even with session_found=false.
                    found = bool(row and row["profile_name"] == query.get("profile_name"))
                    ids = state.lineage.get(sid, [sid]) if query.get("include_ancestors") == "true" else [sid]
                    include_inactive = query.get("include_inactive", "false") == "true"
                    include_compacted = query.get("include_compacted", "false") == "true"
                    rows = [
                        r for r in state.messages
                        if r["session_id"] in ids
                        and _message_visible(r, include_inactive=include_inactive, include_compacted=include_compacted)
                    ]
                    limit = int(query.get("limit", 200))
                    result = {"session_id": sid, "session_found": found}
                    if "after_id" in query:
                        after = int(query["after_id"])
                        rows = [r for r in rows if r["id"] > after]
                        result.update(messages=rows[:limit], has_more=len(rows) > limit, anchor_found=True)
                    else:
                        offset = int(query.get("offset", 0))
                        if query.get("order") == "latest":
                            rows = list(reversed(rows))
                            rows = list(reversed(rows[offset:offset + limit]))
                        else:
                            rows = rows[offset:offset + limit]
                        result["messages"] = rows
                    return self.send_json(200, result)
            return self.send_json(501, {"detail": "unexpected contract request"})

        do_GET = do_PUT = do_PATCH = do_POST = do_DELETE = dispatch

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.delenv("HERMES_AURORA_CP_URL", raising=False)
    monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)
    monkeypatch.delenv("HERMES_AURORA_SESSIONS", raising=False)
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    state.home = tmp_path / "remote-only-profile"
    state.home.mkdir()
    (state.home / 'install_id').write_text('a' * 32)
    (state.home / 'config.yaml').write_text('persistence:\n  provider: aurora\n')
    state.scope = ProfileScope(profile_dir=state.home, name="work")
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


@pytest.fixture
def store(control_plane):
    from persistence.aurora import AuroraBackend
    from tests.persistence.aurora.legacy_wire import label_store
    backend = AuroraBackend()
    try:
        yield label_store(backend, control_plane.scope)
    finally:
        backend.close()


@pytest.fixture
def no_sqlite(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Aurora must not open a SQLite connection")
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(sqlite3.dbapi2, "connect", forbidden)

@pytest.fixture
def physical_owner_enabled(monkeypatch):
    """Qualification opts in explicitly; production defaults remain fail-safe OFF."""
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "1")


@pytest.fixture
def physical_control_plane(control_plane, physical_owner_enabled):
    from tests.persistence.aurora.physical_wire import prepare_home

    prepare_home(control_plane)
    return control_plane


@pytest.fixture
def legacy_local_store(control_plane):
    """Explicit retained compatibility adapter, never public backend fallback."""
    from persistence.aurora import AuroraBackend
    from tests.persistence.aurora.legacy._local import LocalCoordination
    from tests.persistence.aurora.legacy_wire import label_store

    backend = AuroraBackend()
    local = LocalCoordination(control_plane.home, read_only=False)
    try:
        yield label_store(backend, control_plane.scope, local=local)
    finally:
        local.close()
        backend.close()