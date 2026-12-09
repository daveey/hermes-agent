"""Whole public explicit-close recovery against its original SQL transaction."""

import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation.sessions import SQLiteSessionRepository
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp = helpers.cp
loopback_only = helpers.loopback_only

REASONS = [
    None,
    "",
    "tui_close",
    "cli_close",
    "webhook_complete",
    "unknown-close",
    "compression",
    "session_reset",
    "session_switch",
    "idle",
    "daily",
    "suspended",
    "resume_pending_expired",
    "new_session",
    "agent_close",
    "ws_orphan_reap",
    "superseded_by_resume",
    "startup_orphan_reap",
    "tui_shutdown",
    "ws_disconnect",
    "idle_timeout",
    "lru_evict",
    b"tui_close",
    "tui_close\x00suffix",
]
CHILDREN = [
    None,
    ("cli", None),
    ("tool", None),
    ("cli", '{"_branched_from":"root"}'),
    ("cli", '{"_delegate_from":"root"}'),
    ("cli", '{"_reset_from":"root"}'),
    ("cli", '{"_branched_from":"ancestor"}'),
    ("cli", '{"_branched_from":"root","_branched_from":"ancestor"}'),
    ("cli", '{"_branched_from":"ancestor","_branched_from":"root"}'),
    ("cli", b'{"_reset_from":"root"}'),
    ("cli", b'{"_reset_from":"root","x":"\xff"}'),
    ("cli", '{"_reset_from":"root"}\x00tail'),
    ("cli", "broken-json"),
]


def original(conn):
    holder = SimpleNamespace(_execute_write=lambda fn, **kw: fn(conn))
    return SQLiteSessionRepository(SimpleNamespace(holder=lambda: holder))


def seed(cp, reason="tui_close", child=None, ended=80, sid="root"):
    with helpers.database() as conn:
        conn.execute(
            "UPDATE sessions SET ended_at=?,end_reason=? WHERE id='root'",
            (ended, reason),
        )
        if child is not None:
            conn.execute(
                "INSERT INTO sessions(id,parent_session_id,source,model_config,started_at,ended_at) VALUES('child','root',?,?,1700000010,90)",
                child,
            )
        cp.sessions, cp.messages = helpers.rows(conn)
        before = copy.deepcopy(
            (cp.sessions, cp.messages, cp.workers, cp.native_lease, cp.sequence)
        )
        result = original(conn).reopen_if_explicitly_closed(
            sid, provenance="owned-host"
        )
        after = helpers.rows(conn)
    return result, before, after


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("child", CHILDREN)
def test_whole_public_original_predicates_and_all_cells(cp, reason, child):
    expected, before, after = seed(cp, reason, child)
    repo = AuroraSessions(cp.ctx)
    assert (
        repo.reopen_if_explicitly_closed(
            "root", provenance="owned-host", patience_s=0.5
        )
        == expected
    )
    assert (cp.sessions, cp.messages) == after
    assert (cp.workers, cp.native_lease, cp.sequence) == before[2:]
    assert cp.commits == int(before[:2] != after)
    assert all(
        b["operation"] == "session_reopen"
        for p, b in cp.requests
        if p == helpers.PATH + "replace"
    )


@pytest.mark.parametrize("marker", [1, 1.0, True, "1", None, [], {}])
def test_numeric_id_parameter_has_no_text_affinity(cp, marker):
    import json

    with helpers.database() as conn:
        conn.execute(
            "UPDATE sessions SET id='1',ended_at=80,end_reason='tui_close' WHERE id='root'"
        )
        conn.execute("UPDATE messages SET session_id='1' WHERE session_id='root'")
        conn.execute(
            "INSERT INTO sessions(id,parent_session_id,source,model_config,started_at) VALUES('child','1','cli',?,1700000010)",
            (json.dumps({"_reset_from": marker}),),
        )
        cp.sessions, cp.messages = helpers.rows(conn)
        expected = original(conn).reopen_if_explicitly_closed("1", provenance="owned")
        after = helpers.rows(conn)
    assert (
        AuroraSessions(cp.ctx).reopen_if_explicitly_closed("1", provenance="owned")
        == expected
    )
    assert (cp.sessions, cp.messages) == after


@pytest.mark.parametrize("sid,ended", [("missing", 80), ("root", None), ("", 80)])
def test_missing_live_or_empty_argument_is_noop(cp, sid, ended):
    expected, _before, after = seed(cp, ended=ended, sid=sid)
    assert (
        AuroraSessions(cp.ctx).reopen_if_explicitly_closed(sid, provenance="owned")
        == expected
    )
    assert (cp.sessions, cp.messages) == after and cp.commits == 0
    if not sid:
        assert cp.requests == []


@pytest.mark.parametrize(
    "reply",
    [
        (0, {}),
        (500, {}),
        (200, b"bad-json"),
        (409, {"detail": {"reason": "storage_unavailable"}}),
    ],
)
def test_unknown_commit_does_not_reread_or_replay(cp, reply):
    seed(cp)
    cp.reply = reply
    with pytest.raises(PersistenceError):
        AuroraSessions(cp.ctx).reopen_if_explicitly_closed("root", provenance="owned")
    assert sum(p == helpers.PATH + "read" for p, b in cp.requests) == 1
    assert sum(p == helpers.PATH + "replace" for p, b in cp.requests) == 1


def test_proven_conflict_recomputes(cp):
    seed(cp)
    cp.conflicts = 1
    assert (
        AuroraSessions(cp.ctx).reopen_if_explicitly_closed("root", provenance="owned")
        == "tui_close"
    )
    assert sum(p == helpers.PATH + "read" for p, b in cp.requests) == 2
    assert cp.commits == 1


@pytest.mark.parametrize(
    "reason",
    ["scope_not_provisioned", "owner_mismatch", "stale_epoch", "storage_unavailable"],
)
def test_readiness_is_not_empty_success(cp, reason):
    seed(cp)
    cp.read_reply = 409, {"detail": {"reason": reason}}
    with pytest.raises(PersistenceError):
        AuroraSessions(cp.ctx).reopen_if_explicitly_closed("root", provenance="owned")
    assert cp.commits == 0


def test_readonly_and_missing_owner_before_io(cp):
    from persistence.aurora.coordination_cp.session_reopen import reopen

    with pytest.raises(PersistenceError):
        AuroraSessions(replace(cp.ctx, read_only=True)).reopen_if_explicitly_closed("root", provenance="owned")
    with pytest.raises(PersistenceError):
        reopen(replace(cp.ctx, coordination_owner=None), "root", provenance="owned")
    assert cp.requests == []


def test_dead_cp_refuses_no_sqlite(cp):
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.aurora._transport import AuroraTransport

    transport = AuroraTransport(
        client=ControlPlaneClient("http://127.0.0.1:4", token="fixture")
    )
    try:
        with pytest.raises(PersistenceError):
            AuroraSessions(
                replace(cp.ctx, transport=transport)
            ).reopen_if_explicitly_closed("root", provenance="owned")
    finally:
        transport.close()
    assert cp.commits == 0
