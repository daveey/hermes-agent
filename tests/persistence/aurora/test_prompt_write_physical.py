"""Whole original prompt writers including shared GC; runtime SQLite vetoed."""

import hashlib
import json
import sqlite3
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from tests.persistence.aurora.conditional_peer import missing_conditional
from hermes_cli.control_plane import ControlPlaneClient
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.aurora.coordination_cp.transcript_edit import cell, digest
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite._holder import StoreHolder
from tests._fixtures.persistence_sqlite.conversation.sessions import SQLiteSessionRepository
from tests.persistence.aurora import test_transcript_replace_physical as helpers

loopback_only = helpers.loopback_only
PATH = "/v1/coordination/runtime/sessions/prompts/"


def public(conn):
    holder = SimpleNamespace(
        _store_system_prompt=StoreHolder._store_system_prompt,
        _execute_write=lambda fn: fn(conn),
    )
    return SQLiteSessionRepository(SimpleNamespace(holder=lambda: holder))


def source(conn):
    ss, mm = helpers.rows(conn)
    return dict(
        sessions=[{k: cell(v) for k, v in row.items()} for row in ss],
        messages=[
            dict(session_id=r["session_id"], timestamp=cell(r["timestamp"])) for r in mm
        ],
        receipts=[],
        routing=[],
        prompt_revision=0,
        prompts=[
            dict(source_row_order=r[0], hash=cell(r[1]), prompt=cell(r[2]))
            for r in conn.execute(
                "SELECT rowid,hash,prompt FROM system_prompts ORDER BY rowid"
            )
        ],
    )


def action(repo, operation, payload, sid="root"):
    if operation == "system_prompt":
        return repo.update_system_prompt(sid, payload)
    return repo.update_tool_pin(sid, payload)


@pytest.fixture
def cp(tmp_path, monkeypatch):
    with helpers.database() as conn:
        initial = source(conn)
    state = SimpleNamespace(
        source=initial,
        revisions=dict(metadata=2, authority=3, ledger=4, workers=5),
        requests=[],
        commits=0,
        reply=None,
        read_reply=None,
        conflicts=0,
    )
    home = tmp_path / "owner"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            return None

        def respond(self, status, payload):
            if status == 0:
                self.close_connection = True
                return
            data = payload if type(payload) is bytes else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.respond(
                200, dict(session={"id": "root", "source": "cli"}, lineage_ids=["root"])
            )

        def do_PATCH(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.respond(200, dict(updated=True))

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if missing_conditional(self, body, state):
                return
            state.requests.append((self.path, body))
            assert body["install_id"] == "a" * 32 and body["profile_home"] == str(home)
            assert self.headers["Authorization"] == "Bearer fixture"
            if self.path.endswith("/runtime/latest"):
                self.respond(
                    200,
                    dict(
                        epoch=7,
                        revision=state.revisions["authority"],
                        instance_id="fixture",
                    ),
                )
            elif self.path == PATH + "read":
                self.respond(
                    *(
                        state.read_reply
                        or (
                            200,
                            dict(
                                source=state.source,
                                revisions=state.revisions,
                                cut=digest(state.source),
                            ),
                        )
                    )
                )
            elif self.path == PATH + "replace":
                if state.conflicts:
                    state.conflicts -= 1
                    state.revisions["authority"] += 1
                    self.respond(409, dict(detail=dict(reason="revision_conflict")))
                    return
                changed = body["prompts"] != state.source["prompts"]
                state.source.update(
                    sessions=body["sessions"],
                    prompts=body["prompts"],
                    prompt_revision=state.source["prompt_revision"] + int(changed),
                )
                state.revisions["authority"] += 1
                state.commits += 1
                self.respond(
                    *(
                        state.reply
                        or (
                            200,
                            dict(
                                revisions=state.revisions,
                                prompt_revision=state.source["prompt_revision"],
                            ),
                        )
                    )
                )
            else:
                self.respond(404, {})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}
    )
    thread.start()
    transport = AuroraTransport(
        client=ControlPlaneClient(
            f"http://127.0.0.1:{server.server_port}", token="fixture"
        )
    )
    state.ctx = Context(
        transport,
        ProfileScope(profile_dir=home, name="not-owner"),
        False,
        coordination_owner=Owner("a" * 32, str(home)),
    )
    state.repo = AuroraSessions(state.ctx)

    def veto(*a, **kw):
        pytest.fail("Runtime SQLite including memory forbidden")

    monkeypatch.setattr(sqlite3, "connect", veto)
    monkeypatch.setattr(sqlite3.dbapi2, "connect", veto)
    try:
        yield state
    finally:
        transport.close()
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def seed(conn, kind, payload, operation):
    hashed = hashlib.sha256(
        (json.dumps(payload) if operation == "tool_pin" else payload or "").encode()
    ).hexdigest()
    conn.execute(
        "INSERT INTO system_prompts(rowid,hash,prompt) VALUES(3,'unused','garbage'),(6,'shared','kept'),(9,NULL,'null orphan')"
    )
    conn.execute(
        "UPDATE sessions SET system_prompt='inline',system_prompt_hash='shared',tool_names='legacy' WHERE id='root'"
    )
    conn.execute("UPDATE sessions SET tool_names='shared' WHERE id='other'")
    if kind == "collision":
        conn.execute(
            "INSERT INTO system_prompts(rowid,hash,prompt) VALUES(12,?,?)",
            (hashed, "retained collision body"),
        )
    if kind == "blob":
        conn.execute(
            "INSERT INTO system_prompts(rowid,hash,prompt) VALUES(12,?,?)",
            (b"shared", b"raw\x00\xff"),
        )
        conn.execute(
            "UPDATE sessions SET system_prompt_hash=? WHERE id='other'", (b"shared",)
        )
    if kind == "negative":
        conn.execute("UPDATE system_prompts SET rowid=-rowid")


@pytest.mark.parametrize(
    "operation,payload",
    [
        ("system_prompt", None),
        ("system_prompt", ""),
        ("system_prompt", "nul\x00🌊"),
        ("tool_pin", None),
        ("tool_pin", []),
        ("tool_pin", {"z": [1, True, None], "a": "🌊"}),
    ],
)
@pytest.mark.parametrize("kind", ["normal", "collision", "blob", "negative"])
@pytest.mark.parametrize("sid", ["root", "missing"])
def test_public_original_updates_and_shared_gc(cp, operation, payload, kind, sid):
    with helpers.database() as conn:
        seed(conn, kind, payload, operation)
        cp.source = source(conn)
        expected = action(public(conn), operation, payload, sid)
        after = source(conn)
    assert action(cp.repo, operation, payload, sid) == expected
    after["prompt_revision"] = cp.source["prompt_revision"]
    assert cp.source == after
    assert cp.revisions == dict(
        metadata=2, authority=3 + cp.commits, ledger=4, workers=5
    )
    assert all(p.startswith("/v1/coordination/") for p, b in cp.requests)


@pytest.mark.parametrize("operation", ["system_prompt", "tool_pin"])
@pytest.mark.parametrize(
    "reply",
    [
        (0, {}),
        (500, {}),
        (200, b"bad"),
        (200, {}),
        (409, {"detail": {"reason": "storage_unavailable"}}),
    ],
)
def test_unknown_ack_never_rereads_or_replays(cp, operation, reply):
    cp.reply = reply
    with pytest.raises(PersistenceError):
        action(cp.repo, operation, "new")
    assert cp.commits == 1
    assert sum(p == PATH + "read" for p, b in cp.requests) == 1
    assert sum(p == PATH + "replace" for p, b in cp.requests) == 1


@pytest.mark.parametrize(
    "reason", ["storage_unavailable", "owner_mismatch", "stale_epoch"]
)
def test_refusal_no_fallback(cp, reason):
    cp.read_reply = 409, dict(detail=dict(reason=reason))
    with pytest.raises(PersistenceError):
        action(cp.repo, "system_prompt", "new")
    assert cp.commits == 0


def test_wrong_prompt_clock_ack_and_idempotence(cp):
    cp.reply = (
        200,
        dict(
            revisions=dict(metadata=2, authority=4, ledger=4, workers=5),
            prompt_revision=999,
        ),
    )
    with pytest.raises(PersistenceError):
        action(cp.repo, "system_prompt", "new")
    assert cp.commits == 1
    assert sum(p == PATH + "read" for p, b in cp.requests) == 1
    cp.reply = None
    cp.requests.clear()
    action(cp.repo, "system_prompt", "new")
    assert cp.commits == 1
    assert not any(p == PATH + "replace" for p, b in cp.requests)


def test_readonly_owner_conflict_and_dead_cp(cp):
    from persistence.aurora.coordination_cp.prompt_write import change

    for ctx in [
        replace(cp.ctx, read_only=True),
        replace(cp.ctx, coordination_owner=None),
    ]:
        with pytest.raises(PersistenceError):
            change(ctx, "root", "system_prompt", "new")
    assert not cp.requests
    cp.conflicts = 1
    action(cp.repo, "system_prompt", "new")
    assert cp.commits == 1 and sum(p == PATH + "read" for p, b in cp.requests) == 2
    cp.requests.clear()
    transport = AuroraTransport(
        client=ControlPlaneClient("http://127.0.0.1:4", token="fixture")
    )
    try:
        with pytest.raises(PersistenceError):
            action(
                AuroraSessions(replace(cp.ctx, transport=transport)),
                "system_prompt",
                "new",
            )
        assert not cp.requests
    finally:
        transport.close()
