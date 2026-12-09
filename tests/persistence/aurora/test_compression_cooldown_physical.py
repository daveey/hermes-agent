"""Whole public cooldown operations against their original SQLite consumer."""

import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._messages import AuroraMessages
from persistence.conversation.messages import CooldownSnapshot
from persistence.core.errors import PersistenceError, CooldownRestoreRefused
from tests._fixtures.persistence_sqlite.conversation.messages import SQLiteMessageRepository
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp = helpers.cp
loopback_only = helpers.loopback_only


def original(conn):
    holder = SimpleNamespace(
        _execute_write=lambda fn, **kw: fn(conn),
        _write_sql=lambda sql, params: conn.execute(sql, params),
        _read_one=lambda sql, params: conn.execute(sql, params).fetchone(),
    )
    return SQLiteMessageRepository(SimpleNamespace(holder=lambda: holder))


def seed(cp, until=None, error=None):
    conn = helpers.database()
    conn.execute(
        "UPDATE sessions SET compression_failure_cooldown_until=?,compression_failure_error=? WHERE id=?",
        (until, error, "root"),
    )
    cp.sessions, cp.messages = helpers.rows(conn)
    return conn


def outcome(repo, method, sid, args):
    try:
        return "value", getattr(repo, method)(sid, *args)
    except (ValueError, TypeError, OverflowError, CooldownRestoreRefused) as exc:
        return "error", type(exc)


@pytest.mark.parametrize(
    "method,args",
    [
        ("record_compression_cooldown", (12.5,)),
        ("record_compression_cooldown", (12.5, "latest")),
        ("record_compression_cooldown", (float("inf"), "infinite")),
        ("record_compression_cooldown", (float("nan"), None)),
        ("clear_compression_cooldown", ()),
        (
            "restore_compression_cooldown",
            (CooldownSnapshot(present=True, until=3.25, error="restored"),),
        ),
        ("restore_compression_cooldown", (CooldownSnapshot(present=True),)),
        ("restore_compression_cooldown", (CooldownSnapshot(present=False),)),
    ],
)
@pytest.mark.parametrize(
    "until,error",
    [(None, None), (20.0, "old"), (-3.0, b"raw"), ("junk", ""), (b"25", "raw-blob")],
)
def test_mutations_preserve_complete_original_transaction(
    cp, method, args, until, error
):
    with seed(cp, until, error) as conn:
        before = copy.deepcopy(helpers.wire(cp))
        expected = outcome(original(conn), method, "root", args)
        after = helpers.rows(conn)
        assert outcome(cp.repo, method, "root", args) == expected
        assert (cp.sessions, cp.messages) == after
        assert (
            cp.workers == before["workers"]
            and cp.native_lease == before["native_lease"]
        )
        assert cp.sequence == before["transcript"]["sequence"]
        assert cp.commits == int(before != helpers.wire(cp))


@pytest.mark.parametrize(
    "method,args",
    [
        ("record_compression_cooldown", (12.0,)),
        ("clear_compression_cooldown", ()),
        ("restore_compression_cooldown", (CooldownSnapshot(present=True, until=8.0),)),
        ("restore_compression_cooldown", (CooldownSnapshot(present=False),)),
    ],
)
@pytest.mark.parametrize("sid", ["", "missing"])
def test_missing_and_empty_original_semantics(cp, method, args, sid):
    with seed(cp) as conn:
        expected = outcome(original(conn), method, sid, args)
        before = copy.deepcopy(helpers.wire(cp))
        assert outcome(cp.repo, method, sid, args) == expected
        assert helpers.wire(cp) == before and cp.commits == 0


@pytest.mark.parametrize(
    "raw", [None, -2.0, 0.0, 10.0, float("inf"), float("-inf"), "bad", b"12.5", b"\xff"]
)
@pytest.mark.parametrize(
    "method,args",
    [
        ("read_compression_cooldown_snapshot", ()),
        ("read_compression_cooldown", (5.0,)),
    ],
)
def test_readers_preserve_raw_original_conversion_and_readonly(cp, raw, method, args):
    with seed(cp, raw, b"diagnostic") as conn:
        expected = outcome(original(conn), method, "root", args)
        repo = AuroraMessages(replace(cp.ctx, read_only=True))
        assert outcome(repo, method, "root", args) == expected
        assert cp.commits == 0
        assert all(p.endswith("/original-cells/records/read") for p, _ in cp.requests)


@pytest.mark.parametrize(
    "method,args",
    [
        ("read_compression_cooldown_snapshot", ()),
        ("read_compression_cooldown", (5.0,)),
    ],
)
@pytest.mark.parametrize("sid", ["", "missing"])
def test_missing_readers(cp, method, args, sid):
    with seed(cp) as conn:
        assert outcome(cp.repo, method, sid, args) == outcome(
            original(conn), method, sid, args
        )
    assert cp.commits == 0
    if not sid:
        assert cp.requests == []


@pytest.mark.parametrize(
    "method,args",
    [
        ("record_compression_cooldown", (10.0, "new")),
        ("clear_compression_cooldown", ()),
        ("restore_compression_cooldown", (CooldownSnapshot(present=True, until=5.0),)),
    ],
)
@pytest.mark.parametrize(
    "reply",
    [
        (0, {}),
        (500, {}),
        (200, b"bad-json"),
        (409, {"detail": {"reason": "storage_unavailable"}}),
    ],
)
def test_unknown_publication_raises_without_reread_or_replay(cp, method, args, reply):
    with seed(cp, 30.0, "old"):
        cp.reply = reply
        failure = None
        try:
            getattr(cp.repo, method)("root", *args)
        except PersistenceError as exc:
            failure = exc
        assert isinstance(failure, PersistenceError)
        assert sum(p == helpers.PATH + "session/read" for p, _ in cp.requests) == 1
        assert sum(p == helpers.PATH + "session/patch" for p, _ in cp.requests) == 1


@pytest.mark.parametrize(
    "reason",
    ["owner_mismatch", "scope_not_provisioned", "storage_unavailable", "stale_epoch"],
)
def test_readiness_is_not_empty_or_local(cp, reason):
    cp.read_reply = 409, {"detail": {"reason": reason}}
    with pytest.raises(PersistenceError):
        cp.repo.record_compression_cooldown("root", 9.0)
    with pytest.raises(PersistenceError):
        cp.repo.read_compression_cooldown_snapshot("root")
    assert cp.commits == 0


def test_readonly_refuses_before_write_io(cp):
    with pytest.raises(PersistenceError):
        AuroraMessages(replace(cp.ctx, read_only=True)).clear_compression_cooldown(
            "root"
        )
    assert cp.requests == []


def test_proven_conflict_recomputes_only_once(cp):
    cp.conflicts = 1
    cp.repo.record_compression_cooldown("root", 90.0, "latest")
    assert cp.commits == 1
    assert sum(p == helpers.PATH + "session/read" for p, _ in cp.requests) == 2
    assert cp.repo.read_compression_cooldown_snapshot("root") == CooldownSnapshot(
        present=True, until=90.0, error="latest"
    )


@pytest.mark.parametrize("vanished", [False, True])
def test_compensation_verifies_real_postcommit_cut(cp, monkeypatch, vanished):
    request = cp.ctx.transport.request

    def interleaved(method, path, **kwargs):
        result = request(method, path, **kwargs)
        if path.endswith("/transcript/edit/session/patch"):
            if vanished:
                cp.sessions[:] = [row for row in cp.sessions if row["id"] != "root"]
            else:
                cp.sessions[0]["compression_failure_error"] = "concurrent change"
        return result

    monkeypatch.setattr(cp.ctx.transport, "request", interleaved)
    saved = CooldownSnapshot(present=True, until=7.0, error="expected")
    result = outcome(cp.repo, "restore_compression_cooldown", "root", (saved,))
    assert result == (
        ("value", None) if vanished else ("error", CooldownRestoreRefused)
    )
    assert cp.commits == 1
    assert sum(p.endswith("/original-cells/records/read") for p, _ in cp.requests) == 1


@pytest.mark.parametrize("until", [None, True, -10.0, "12.5", "bad", b"12.5"])
def test_record_preserves_bound_real_affinity(cp, until):
    with seed(cp, 20.0, "old") as conn:
        expected = outcome(
            original(conn), "record_compression_cooldown", "root", (until, None)
        )
        after = helpers.rows(conn)
        assert (
            outcome(cp.repo, "record_compression_cooldown", "root", (until, None))
            == expected
        )
        assert (cp.sessions, cp.messages) == after
