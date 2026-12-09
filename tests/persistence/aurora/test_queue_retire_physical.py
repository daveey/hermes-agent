"""Whole public never-drained retirement oracle; runtime SQLite is vetoed."""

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

PAYLOADS = [
    None,
    "",
    "{}",
    "invalid",
    '{"_queued_prompt":1}',
    '{"_queued_prompt":true}',
    '{"_queued_prompt":1.0}',
    '{"_queued_prompt":"1"}',
    '{"_queued_prompt":0}',
    '{"_queued_prompt":null}',
    '{"_queued_prompt":[]}',
    '{"_queued_prompt":1,"_queued_prompt":0}',
    '{"_queued_prompt":0,"_queued_prompt":1}',
    '{"_queued_prompt":1}\x00ignored',
    "{_queued_prompt:1}",
    b'{"_queued_prompt":1}',
    b'{"_queued_prompt":1,"x":"\xff"}',
]


def public(conn):
    holder = SimpleNamespace(_execute_write=lambda fn: fn(conn))
    return SQLiteSessionRepository(SimpleNamespace(holder=lambda: holder))


def seed(conn, payload):
    conn.execute("UPDATE messages SET display_metadata=?", (payload,))
    conn.execute(
        "INSERT INTO messages(session_id,role,content,timestamp,display_metadata,active,compacted) VALUES('root','assistant','not-user',99,?,1,0)",
        (payload,),
    )
    conn.execute(
        "UPDATE sessions SET ended_at=80,end_reason='agent_close' WHERE id='root'"
    )


@pytest.mark.parametrize("payload", PAYLOADS)
@pytest.mark.parametrize("sid", ["root", "missing"])
def test_public_retirement_matches_original_full_rows(cp, payload, sid):
    with helpers.database() as conn:
        seed(conn, payload)
        cp.sessions, cp.messages = helpers.rows(conn)
        cp.sequence = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='messages'"
        ).fetchone()[0]
        before = copy.deepcopy((cp.sessions, cp.messages, cp.workers, cp.native_lease))
        expected = public(conn).retire_undrained_queue_rows(sid)
        after = helpers.rows(conn)
        sequence = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='messages'"
        ).fetchone()[0]
    repo = AuroraSessions(cp.ctx)
    assert repo.retire_undrained_queue_rows(sid) == expected
    assert (cp.sessions, cp.messages) == after
    assert cp.sequence == sequence
    assert (cp.workers, cp.native_lease) == before[2:]
    assert cp.sessions == before[0]  # counts/end/runtime clocks are not repaired
    assert cp.commits == int(expected != 0)
    assert repo.retire_undrained_queue_rows(sid) == 0
    assert cp.commits == int(expected != 0)


def queued(cp):
    cp.messages[0]["display_metadata"] = '{"_queued_prompt":1}'
    return AuroraSessions(cp.ctx)


@pytest.mark.parametrize(
    "reply",
    [
        (0, {}),
        (500, {}),
        (200, b"not-json"),
        (409, {"detail": {"reason": "storage_unavailable"}}),
    ],
)
def test_unknown_outcome_never_reobserves_or_replays(cp, reply):
    repo = queued(cp)
    cp.reply = reply
    with pytest.raises(PersistenceError):
        repo.retire_undrained_queue_rows("root")
    assert sum(p == helpers.PATH + "read" for p, b in cp.requests) == 1
    assert sum(p == helpers.PATH + "replace" for p, b in cp.requests) == 1


def test_proven_conflict_recomputes(cp):
    repo = queued(cp)
    cp.conflicts = 1
    assert repo.retire_undrained_queue_rows("root") == 1
    assert sum(p == helpers.PATH + "read" for p, b in cp.requests) == 2
    assert cp.commits == 1


@pytest.mark.parametrize("reason", ["scope_not_provisioned", "storage_unavailable"])
def test_unready_read_does_not_return_empty_success(cp, reason):
    repo = queued(cp)
    cp.read_reply = 409, {"detail": {"reason": reason}}
    with pytest.raises(PersistenceError):
        repo.retire_undrained_queue_rows("root")
    assert cp.commits == 0


def test_readonly_and_absent_owner_fail_before_http(cp):
    from persistence.aurora.coordination_cp.queue_retire import retire

    before = list(cp.requests)
    with pytest.raises(PersistenceError):
        AuroraSessions(replace(cp.ctx, read_only=True)).retire_undrained_queue_rows(
            "root"
        )
    with pytest.raises(PersistenceError):
        retire(replace(cp.ctx, coordination_owner=None), "root")
    assert cp.requests == before


def test_dead_cp_refuses_without_sqlite_fallback(cp):
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.aurora._transport import AuroraTransport

    transport = AuroraTransport(
        client=ControlPlaneClient("http://127.0.0.1:4", token="fixture")
    )
    before = copy.deepcopy(helpers.wire(cp))
    try:
        with pytest.raises(PersistenceError):
            AuroraSessions(
                replace(cp.ctx, transport=transport)
            ).retire_undrained_queue_rows("root")
    finally:
        transport.close()
    assert helpers.wire(cp) == before and cp.commits == 0


def test_bad_clock_ack_is_not_accepted_or_replayed(cp):
    repo = queued(cp)
    cp.reply = 200, dict(revisions=dict(metadata=2, authority=999, ledger=4, workers=5))
    with pytest.raises(PersistenceError):
        repo.retire_undrained_queue_rows("root")
    assert sum(p == helpers.PATH + "read" for p, b in cp.requests) == 1
    assert sum(p == helpers.PATH + "replace" for p, b in cp.requests) == 1


def test_live_locks_do_not_block_accept_row_retirement(cp):
    repo = queued(cp)
    cp.workers["compression_locks"] = [
        dict(session_id="root", holder="opaque-live", acquired_at=1.0, expires_at=1e20)
    ]
    cp.workers["turn_leases"] = [
        dict(
            conversation_id="root",
            holder="opaque-live",
            acquired_at=1.0,
            expires_at=1e20,
        )
    ]
    before = copy.deepcopy(cp.workers)
    assert repo.retire_undrained_queue_rows("root") == 1
    assert cp.workers == before

@pytest.mark.parametrize('retired_compacted', [0, 1])
@pytest.mark.parametrize('survivor_active', [0, 1])
def test_retirement_reindexes_surviving_copy_with_original_visibility_triggers(cp, retired_compacted, survivor_active):
    with helpers.database() as conn:
        conn.execute('DELETE FROM messages')
        for mid, identity, queued, active, compacted in [
                (1, 'shared', '{"_queued_prompt":1}', 1, retired_compacted),
                (2, 'middle', None, 1, 0),
                (3, 'shared', None, survivor_active, 1-survivor_active)]:
            conn.execute('INSERT INTO messages(id,session_id,role,content,timestamp,display_identity,display_metadata,active,compacted) VALUES(?,?,?,?,?,?,?,?,?)',
                (mid, 'root', 'user', identity, 42., identity, queued, active, compacted))
        cp.sessions, cp.messages = helpers.rows(conn)
        cp.sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()[0]
        before = copy.deepcopy((cp.sessions, cp.workers, cp.native_lease, cp.sequence))
        want = public(conn).retire_undrained_queue_rows('root')
        expected = helpers.rows(conn)
    assert AuroraSessions(cp.ctx).retire_undrained_queue_rows('root') == want == 1
    assert (cp.sessions, cp.messages) == expected
    assert (cp.sessions, cp.workers, cp.native_lease, cp.sequence) == before
    assert cp.commits == 1
    assert sum(path == helpers.PATH+'read' for path, body in cp.requests) == 1
