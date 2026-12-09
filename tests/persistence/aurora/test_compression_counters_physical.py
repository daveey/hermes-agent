"""Public compression counter mutations against the original SQL transaction."""

import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._lineage import AuroraLineage
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation.lineage import SQLiteLineageRepository
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp = helpers.cp
loopback_only = helpers.loopback_only
SETTERS = [
    "set_compression_fallback_streak",
    "set_compression_ineffective_count",
    "set_compression_overload_streak",
]


def original(conn):
    holder = SimpleNamespace(
        _execute_write=lambda fn, **kw: fn(conn),
        _write_sql=lambda sql, params: conn.execute(sql, params),
        _read_one=lambda sql, params: conn.execute(sql, params).fetchone(),
    )
    return SQLiteLineageRepository(SimpleNamespace(holder=lambda: holder))


def seed(cp, method, args, *, raw=3, sid="root"):
    with helpers.database() as conn:
        conn.execute(
            "UPDATE sessions SET compression_overload_streak=? WHERE id='root'", (raw,)
        )
        cp.sessions, cp.messages = helpers.rows(conn)
        before = copy.deepcopy(
            (cp.sessions, cp.messages, cp.workers, cp.native_lease, cp.sequence)
        )
        expected = getattr(original(conn), method)(sid, *args)
        after = helpers.rows(conn)
    return expected, before, after


@pytest.mark.parametrize("method", SETTERS)
@pytest.mark.parametrize("value", [-12, 0, 7, "12", 4.9, True, 2**63 - 1])
def test_setters_preserve_all_original_cells(cp, method, value):
    expected, before, after = seed(cp, method, (value,))
    assert getattr(AuroraLineage(cp.ctx), method)("root", value) == expected
    assert (cp.sessions, cp.messages) == after
    assert (cp.workers, cp.native_lease, cp.sequence) == before[2:]
    assert cp.commits == int(before[:2] != after)


@pytest.mark.parametrize(
    "raw",
    [
        -10,
        0,
        3,
        3.5,
        "5tail",
        "  -2.5e1tail",
        b"4tail",
        "nonnumeric",
        2**63 - 1,
        float(2**63),
        "0" * 5000 + "4tail",
    ],
)
def test_increment_is_sql_addition_not_clamped_record_conversion(cp, raw):
    expected, before, after = seed(
        cp, "increment_compression_overload_streak", (), raw=raw
    )
    assert (
        AuroraLineage(cp.ctx).increment_compression_overload_streak("root") == expected
    )
    assert (cp.sessions, cp.messages) == after
    assert (cp.workers, cp.native_lease, cp.sequence) == before[2:]
    assert cp.commits == int(before[:2] != after)


@pytest.mark.parametrize(
    "value",
    [
        None,
        0,
        -10,
        32.5,
        "31.5",
        "invalid",
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
    ],
)
def test_deadline_original_normalization(cp, value):
    expected, before, after = seed(cp, "set_compression_recovery_deadline", (value,))
    assert (
        AuroraLineage(cp.ctx).set_compression_recovery_deadline("root", value)
        == expected
    )
    assert (cp.sessions, cp.messages) == after
    assert (cp.workers, cp.native_lease, cp.sequence) == before[2:]


@pytest.mark.parametrize(
    "method,args",
    [(m, (8,)) for m in SETTERS]
    + [
        ("set_compression_recovery_deadline", (80.0,)),
        ("increment_compression_overload_streak", ()),
    ],
)
@pytest.mark.parametrize("sid", ["", "missing"])
def test_missing_and_empty_match_original(cp, method, args, sid):
    expected, _before, after = seed(cp, method, args, sid=sid)
    assert getattr(AuroraLineage(cp.ctx), method)(sid, *args) == expected
    assert (cp.sessions, cp.messages) == after and cp.commits == 0
    if not sid:
        assert cp.requests == []


@pytest.mark.parametrize("value", [2**63, "bad", None])
@pytest.mark.parametrize("method", SETTERS)
def test_invalid_integer_bind_refuses_before_http(cp, method, value):
    failure = None
    try:
        getattr(AuroraLineage(cp.ctx), method)("root", value)
    except (OverflowError, ValueError, TypeError, PersistenceError) as exc:
        failure = exc
    expected = (
        TypeError if value is None else ValueError if value == "bad" else OverflowError
    )
    assert isinstance(failure, expected)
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
def test_unknown_commit_never_rereads_or_replays(cp, reply):
    cp.reply = reply
    with pytest.raises(PersistenceError):
        AuroraLineage(cp.ctx).increment_compression_overload_streak("root")
    assert sum(p == helpers.PATH + "session/read" for p, b in cp.requests) == 1
    assert sum(p == helpers.PATH + "session/patch" for p, b in cp.requests) == 1


def test_only_proven_conflict_recomputes(cp):
    cp.conflicts = 1
    assert AuroraLineage(cp.ctx).increment_compression_overload_streak("root") == 1
    assert sum(p == helpers.PATH + "session/read" for p, b in cp.requests) == 2
    assert cp.commits == 1


@pytest.mark.parametrize(
    "reason",
    ["scope_not_provisioned", "owner_mismatch", "stale_epoch", "storage_unavailable"],
)
def test_readiness_failures_are_not_empty_or_local(cp, reason):
    cp.read_reply = 409, {"detail": {"reason": reason}}
    with pytest.raises(PersistenceError):
        AuroraLineage(cp.ctx).set_compression_fallback_streak("root", 4)
    assert cp.commits == 0


def test_readonly_and_absent_owner_fail_before_io(cp):
    from persistence.aurora.coordination_cp.compression_counters import change

    with pytest.raises(PersistenceError):
        AuroraLineage(replace(cp.ctx, read_only=True)).increment_compression_overload_streak("root")
    # The physical helper requires ownership. The ownerless public repository
    # intentionally retains its pre-existing CP session API contract.
    with pytest.raises(PersistenceError):
        change(replace(cp.ctx, coordination_owner=None), "root", "compression_overload_streak", bump=True)
    assert cp.requests == []


def test_same_public_counter_roundtrip_on_original_owner_cut(cp):
    repo = AuroraLineage(cp.ctx)
    repo.set_compression_fallback_streak("root", 2)
    repo.set_compression_ineffective_count("root", 3)
    assert repo.increment_compression_overload_streak("root") == 1
    repo.set_compression_recovery_deadline("root", 1800000000.0)
    assert repo.compression_fallback_streak("root") == 2
    assert repo.compression_ineffective_count("root") == 3
    assert repo.compression_overload_streak("root") == 1
    assert repo.compression_recovery_deadline("root") == 1800000000.0


@pytest.mark.parametrize("raw", [float("inf"), float("-inf")])
def test_failed_return_conversion_never_publishes(cp, raw):
    with helpers.database() as conn:
        conn.execute(
            "UPDATE sessions SET compression_overload_streak=? WHERE id='root'", (raw,)
        )
        cp.sessions, cp.messages = helpers.rows(conn)
    before = copy.deepcopy(helpers.wire(cp))
    with pytest.raises(OverflowError):
        AuroraLineage(cp.ctx).increment_compression_overload_streak("root")
    assert helpers.wire(cp) == before and cp.commits == 0


READERS = [name.removeprefix("set_") for name in SETTERS] + [
    "compression_recovery_deadline"
]
RAW_READS = [
    -10,
    0,
    3,
    3.5,
    "5tail",
    "broken",
    b"4",
    b"\xff",
    2**63 - 1,
    float(2**63),
    float("inf"),
    float("-inf"),
]


def read_outcome(repo, method, sid):
    try:
        return ("value", getattr(repo, method)(sid))
    except (ValueError, TypeError, OverflowError) as exc:
        return ("error", type(exc).__name__)


@pytest.mark.parametrize("method", READERS)
@pytest.mark.parametrize("raw", RAW_READS)
def test_each_getter_matches_original_raw_column_not_rich_record(cp, method, raw):
    with helpers.database() as conn:
        conn.execute("UPDATE sessions SET " + method + "=? WHERE id='root'", (raw,))
        cp.sessions, cp.messages = helpers.rows(conn)
        expected = read_outcome(original(conn), method, "root")
    before = copy.deepcopy(helpers.wire(cp))
    assert (
        read_outcome(AuroraLineage(replace(cp.ctx, read_only=True)), method, "root")
        == expected
    )
    assert helpers.wire(cp) == before and cp.commits == 0
    assert len(cp.requests) == 1


@pytest.mark.parametrize("method", READERS)
@pytest.mark.parametrize("sid", ["", "missing"])
def test_getter_missing_and_empty_is_authorized_zero(cp, method, sid):
    assert getattr(AuroraLineage(cp.ctx), method)(sid) == 0
    assert cp.commits == 0
    if not sid:
        assert cp.requests == []


@pytest.mark.parametrize("method", READERS)
def test_getter_owner_and_readiness_are_not_missing_defaults(cp, method):
    from persistence.aurora.coordination_cp.compression_counters import read

    with pytest.raises(PersistenceError):
        read(replace(cp.ctx, coordination_owner=None), "root", method, int, 0)
    assert cp.requests == []
    cp.read_reply = 409, {"detail": {"reason": "storage_unavailable"}}
    with pytest.raises(PersistenceError):
        getattr(AuroraLineage(cp.ctx), method)("root")
    assert cp.commits == 0


def test_dead_cp_touches_no_sqlite(cp):
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.aurora._transport import AuroraTransport

    transport = AuroraTransport(
        client=ControlPlaneClient("http://127.0.0.1:4", token="fixture")
    )
    try:
        with pytest.raises(PersistenceError):
            AuroraLineage(
                replace(cp.ctx, transport=transport)
            ).increment_compression_overload_streak("root")
    finally:
        transport.close()
    assert cp.commits == 0
