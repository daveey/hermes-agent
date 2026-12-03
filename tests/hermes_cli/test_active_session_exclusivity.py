"""Per-session exclusivity in the active-session registry.

The property under test is a correctness one, and it is separate from capacity:
AT MOST ONE LIVE OWNER MAY RUN A GIVEN STORED SESSION, whether or not an
operator configured ``max_concurrent_sessions``.

It matters because a second owner does not merely duplicate work. It loads its
own snapshot of the transcript, reasons from a history that does not include the
first owner's in-flight turn, and then appends to the same stored session -- so
the conversation ends up containing two replies that never saw each other. That
was observed in practice before this fence existed: two gateway processes
resumed one stored session, neither was refused, and both wrote to it.

The old behaviour is worth stating precisely, because it looked deliberate: with
no cap configured, ``try_acquire_active_session`` returned a disabled no-op lease
and never touched the registry at all. Capacity being unconfigured was silently
treated as "concurrent writers to one session are fine", which it never is.
"""

import itertools
import os

import pytest

from hermes_cli.active_sessions import (
    MAX_CONCURRENT_SESSIONS,
    SESSION_NOT_OWNED,
    SESSION_OWNER_BUSY,
    active_session_registry_snapshot,
    release_active_session,
    try_acquire_active_session,
)

@pytest.fixture(autouse=True)
def _isolated_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))

_owner_seq = itertools.count()

def acquire(session_id, config=None, surface="tui", live_id=None):
    """Acquire as a DISTINCT owner unless a live id is given explicitly.

    The live session id is half of writer identity, so a helper that reused one
    would model every acquisition as the same tab re-acquiring its own session --
    which is re-entrancy, not the concurrent-writer case these tests are about.
    Distinct by default; shared only where a test means it.
    """
    return try_acquire_active_session(
        session_id=session_id,
        surface=surface,
        config=config if config is not None else {},
        metadata={"live_session_id": live_id or f"live-{next(_owner_seq)}"},
    )

def test_no_cap_configured_still_fences_one_session():
    """The case the old code got wrong, and the reason this fence exists.

    ``max_concurrent_sessions`` unset must not mean "anyone may write to any
    session at any time".
    """
    lease_a, refused = acquire("S")
    assert lease_a is not None and refused is None

    lease_b, refusal = acquire("S")
    assert lease_b is None, "a second live owner of one session must be refused"
    assert refusal.reason == SESSION_NOT_OWNED
    # The message is for a person; the reason is the contract. Both are present.
    assert "S" in str(refusal)

    # And exactly one holder is recorded -- a refusal must not leave a slot behind.
    assert len(active_session_registry_snapshot()) == 1

def test_different_sessions_still_run_concurrently():
    """Exclusivity is PER SESSION. It is not a global mutex.

    Getting this wrong would be worse than the bug: it would serialise every
    conversation on the machine behind whichever one started first.
    """
    lease_1, refused_1 = acquire("S1")
    lease_2, refused_2 = acquire("S2")
    assert lease_1 is not None and refused_1 is None
    assert lease_2 is not None and refused_2 is None
    assert len(active_session_registry_snapshot()) == 2

def test_global_capacity_still_applies_independently():
    """The capacity policy is untouched, and refuses for its own reason."""
    config = {"max_concurrent_sessions": 2}
    assert acquire("S1", config)[0] is not None
    assert acquire("S2", config)[0] is not None

    lease, refusal = acquire("S3", config)
    assert lease is None
    assert refusal.reason == MAX_CONCURRENT_SESSIONS, (
        "a capacity refusal must not be reported as an ownership refusal: a client "
        "retries one and must not retry the other the same way"
    )

def test_capacity_and_exclusivity_are_not_the_same_switch():
    """Both refusals exist under a configured cap, and say different things."""
    config = {"max_concurrent_sessions": 4}
    assert acquire("S", config)[0] is not None
    lease, refusal = acquire("S", config)
    assert lease is None
    assert refusal.reason == SESSION_NOT_OWNED, (
        "with capacity to spare, the refusal can only be about ownership"
    )

def test_a_dead_owner_is_pruned_and_a_successor_may_acquire():
    """A crashed owner must not hold a session hostage forever.

    Written as a registry entry for a pid that cannot exist, because that is what
    a crashed process leaves behind -- the pruning path is what makes the fence
    survivable rather than a way to lock yourself out permanently.
    """
    lease, _ = acquire("S")
    assert lease is not None

    # Rewrite the holder as a process that is gone.
    from hermes_cli.active_sessions import _read_entries, _state_path, _write_entries

    entries = _read_entries(_state_path())
    assert len(entries) == 1
    entries[0]["pid"] = 0x7FFFFFFE
    entries[0]["process_start_time"] = 1.0
    _write_entries(_state_path(), entries)

    successor, refusal = acquire("S")
    assert successor is not None, f"a dead owner must not block a successor: {refusal}"
    assert len(active_session_registry_snapshot()) == 1

def test_a_recycled_pid_does_not_keep_a_lease_alive():
    """Identity is (pid, process start time), not a pid.

    A pid alone is not identity -- the number is reused, and on a busy machine it
    is reused quickly. An entry claiming OUR pid but a start time we never had is
    a dead owner whose number was handed to somebody else.
    """
    lease, _ = acquire("S")
    assert lease is not None

    from hermes_cli.active_sessions import _read_entries, _state_path, _write_entries

    entries = _read_entries(_state_path())
    entries[0]["pid"] = os.getpid()
    entries[0]["process_start_time"] = 1.0  # not when this process started
    _write_entries(_state_path(), entries)

    successor, refusal = acquire("S")
    assert successor is not None, f"a recycled pid must not hold a session: {refusal}"

def test_release_lets_the_next_owner_in():
    """The ordinary handoff: A finishes, B proceeds."""
    lease_a, _ = acquire("S")
    assert lease_a is not None
    assert acquire("S")[0] is None

    release_active_session(lease_a)
    assert active_session_registry_snapshot() == []

    lease_b, refusal = acquire("S")
    assert lease_b is not None, f"after release the session must be acquirable: {refusal}"

def test_release_is_idempotent_and_only_drops_its_own_lease():
    """Releasing twice must not free somebody else's session."""
    lease_a, _ = acquire("S1")
    lease_b, _ = acquire("S2")
    release_active_session(lease_a)
    release_active_session(lease_a)
    held = {entry.get("session_id") for entry in active_session_registry_snapshot()}
    assert held == {"S2"}
    assert lease_b is not None

def test_a_session_with_no_stored_id_is_exempt():
    """An unsaved draft has no identity, and must not exclude every other one.

    Treating "" as a session id would make the first unsaved composer on the
    machine refuse every other one -- a fence that fires on sessions that cannot
    collide by construction.
    """
    assert acquire("")[0] is not None
    assert acquire("")[0] is not None, "empty ids do not collide with each other"

def test_the_same_live_session_may_re_acquire_its_own_lease():
    """Re-entrancy, and the reason it is not a hole in the fence.

    A live session whose record was rebuilt in place loses its reference to the
    lease it already holds. Without this it would be fenced out of its own
    session by its own leak -- permanently, because pruning only removes entries
    whose PROCESS is dead and this one is alive.

    Identity is (pid, live session id): another process differs by pid, another
    tab in this process differs by live id. Only the same writer matches.
    """
    lease_a, _ = acquire("S", live_id="tab-1")
    assert lease_a is not None

    again, refusal = acquire("S", live_id="tab-1")
    assert again is not None, f"a writer must not be fenced out by its own leak: {refusal}"
    assert len(active_session_registry_snapshot()) == 1, "and it must not double-book"

    # A DIFFERENT live session in the same process is still a second writer: each
    # holds its own snapshot of the transcript, so the hazard is unchanged.
    other, refusal = acquire("S", live_id="tab-2")
    assert other is None
    assert refusal.reason == SESSION_NOT_OWNED


def _seed_foreign_holder(monkeypatch, holder_pid: int, *, registry_home=None, session_id: str = "S"):
    """Write a live-looking lease held by another process ``holder_pid``."""
    from hermes_cli import active_sessions
    from hermes_cli.active_sessions import _state_path, _write_entries

    if registry_home is not None:
        registry_home.mkdir(parents=True, exist_ok=True)
    state_path = _state_path(registry_home)
    _write_entries(
        state_path,
        [
            {
                "lease_id": "foreign-lease-1",
                "session_id": session_id,
                "pid": holder_pid,
                "surface": "desktop",
                "started_at": 1700000000.0,
                "updated_at": 1700000000.0,
                "track_liveness": True,
                "metadata": {"live_session_id": "foreign-live"},
            }
        ],
    )
    monkeypatch.setattr(active_sessions, "_pid_liveness", lambda pid, *a, **kw: True)


def _write_always_on_state(
    root,
    *,
    port: int,
    pid: int,
    superseded=None,
    demoted=None,
    active_port=None,
    warming=None,
    creation_time: str | None = None,
):
    import json

    always_on = root / "desktop-ssh" / "always-on"
    backends = always_on / "backends"
    backends.mkdir(parents=True, exist_ok=True)
    record = {"schemaVersion": 1, "kind": "always-on-backend", "pid": pid, "port": port}
    if creation_time is not None:
        record["creationTime"] = creation_time
    (backends / f"{port}.json").write_text(json.dumps(record), encoding="utf-8")
    if superseded is not None:
        (always_on / "superseded.json").write_text(json.dumps(superseded), encoding="utf-8")
    if demoted is not None:
        (always_on / "demoted.json").write_text(json.dumps(demoted), encoding="utf-8")
    if active_port is not None or warming is not None:
        active_doc = {}
        if active_port is not None:
            active_doc["port"] = active_port
        if warming is not None:
            active_doc["warming"] = warming
        (always_on / "active.json").write_text(json.dumps(active_doc), encoding="utf-8")


@pytest.mark.parametrize(
    "state_kwargs",
    [
        {"superseded": {"9148": 1700000100.0}, "active_port": 9149},
        {"demoted": {"9148": 1700000100.0}, "active_port": 9149},
        {"active_port": 9149},
    ],
    ids=["superseded", "demoted", "non-active-port"],
)
def test_draining_always_on_backend_refuses_with_owner_busy(tmp_path, monkeypatch, state_kwargs):
    """A lease held by a superseded/draining always-on backend is transient busy, not another window."""
    holder_pid = os.getpid() + 10000
    hermes_home = tmp_path / ".hermes"
    _seed_foreign_holder(monkeypatch, holder_pid, session_id="20261203_085214_57dc61")
    _write_always_on_state(hermes_home, port=9148, pid=holder_pid, **state_kwargs)

    lease, refusal = acquire("20261203_085214_57dc61", surface="desktop")
    assert lease is None
    assert refusal.reason == SESSION_OWNER_BUSY
    text = str(refusal)
    assert "previous Hermes backend (port 9148)" in text
    assert "another Hermes window/terminal" not in text
    assert "Details: session 20261203_085214_57dc61 opened by desktop" in text


def test_active_always_on_backend_still_refuses_not_owned(tmp_path, monkeypatch):
    """If the holder is the CURRENT active always-on backend (even with stale superseded/demoted), keep SESSION_NOT_OWNED."""
    holder_pid = os.getpid() + 10001
    hermes_home = tmp_path / ".hermes"
    _seed_foreign_holder(monkeypatch, holder_pid, session_id="S-active")
    _write_always_on_state(
        hermes_home,
        port=9149,
        pid=holder_pid,
        superseded={"9149": 1700000100.0},
        demoted={"9149": 1700000100.0},
        active_port=9149,
    )

    lease, refusal = acquire("S-active", surface="desktop")
    assert lease is None
    assert refusal.reason == SESSION_NOT_OWNED
    assert "another Hermes window/terminal" in str(refusal)


def test_warming_always_on_backend_still_refuses_not_owned(tmp_path, monkeypatch):
    """A port listed in active.json warming[] is not draining and must stay SESSION_NOT_OWNED."""
    holder_pid = os.getpid() + 10004
    hermes_home = tmp_path / ".hermes"
    _seed_foreign_holder(monkeypatch, holder_pid, session_id="S-warming")
    _write_always_on_state(hermes_home, port=9150, pid=holder_pid, active_port=9149, warming=[9150])

    lease, refusal = acquire("S-warming", surface="desktop")
    assert lease is None
    assert refusal.reason == SESSION_NOT_OWNED


def test_stale_custody_record_with_recycled_pid_fails_closed_to_not_owned(tmp_path, monkeypatch):
    """A stale backends/<port>.json whose linux creationTime disagrees with /proc/<pid>/stat must not match."""
    from hermes_cli import active_sessions

    holder_pid = os.getpid() + 10005
    hermes_home = tmp_path / ".hermes"
    _seed_foreign_holder(monkeypatch, holder_pid, session_id="S-recycled")
    _write_always_on_state(
        hermes_home,
        port=9148,
        pid=holder_pid,
        superseded={"9148": 1700000100.0},
        active_port=9149,
        creation_time="linux:103811793",
    )
    monkeypatch.setattr(active_sessions, "_linux_proc_starttime", lambda pid: "999999999")

    lease, refusal = acquire("S-recycled", surface="desktop")
    assert lease is None
    assert refusal.reason == SESSION_NOT_OWNED

    # When creationTime matches the live process starttime, it IS recognized as draining.
    monkeypatch.setattr(active_sessions, "_linux_proc_starttime", lambda pid: "103811793")
    lease2, refusal2 = acquire("S-recycled", surface="desktop")
    assert lease2 is None
    assert refusal2.reason == SESSION_OWNER_BUSY


def test_same_process_different_tab_stays_not_owned_even_if_pid_in_backends(tmp_path):
    """pid == os.getpid() must never be classified as a draining foreign backend."""
    hermes_home = tmp_path / ".hermes"
    lease_a, _ = acquire("S-self", surface="desktop", live_id="tab-a")
    assert lease_a is not None
    _write_always_on_state(
        hermes_home,
        port=9148,
        pid=os.getpid(),
        superseded={"9148": 1700000100.0},
        active_port=9149,
    )

    lease_b, refusal = acquire("S-self", surface="desktop", live_id="tab-b")
    assert lease_b is None
    assert refusal.reason == SESSION_NOT_OWNED


def test_active_port_wins_even_when_stale_custody_file_sorts_first(tmp_path, monkeypatch):
    """If a stale 9148.json (without creationTime) sorts before active 9149.json for the same pid, active wins."""
    holder_pid = os.getpid() + 10006
    hermes_home = tmp_path / ".hermes"
    _seed_foreign_holder(monkeypatch, holder_pid, session_id="S-multi")
    _write_always_on_state(hermes_home, port=9148, pid=holder_pid, superseded={"9148": 1700000100.0}, active_port=9149)
    _write_always_on_state(hermes_home, port=9149, pid=holder_pid, active_port=9149)

    lease, refusal = acquire("S-multi", surface="desktop")
    assert lease is None
    assert refusal.reason == SESSION_NOT_OWNED


def test_profile_home_resolves_root_always_on_draining_backend(tmp_path, monkeypatch):
    """Profile registries live under <root>/profiles/<name>, while always-on metadata lives under <root>."""
    holder_pid = os.getpid() + 10002
    hermes_home = tmp_path / ".hermes"
    profile_home = hermes_home / "profiles" / "coach"
    _seed_foreign_holder(monkeypatch, holder_pid, registry_home=profile_home, session_id="S-prof")
    _write_always_on_state(hermes_home, port=9148, pid=holder_pid, superseded={"9148": 1700000100.0})

    lease, refusal = try_acquire_active_session(
        session_id="S-prof",
        surface="desktop",
        config={},
        registry_home=profile_home,
        metadata={"live_session_id": "live-prof"},
    )
    assert lease is None
    assert refusal.reason == SESSION_OWNER_BUSY


def test_corrupt_always_on_metadata_fails_closed_to_not_owned(tmp_path, monkeypatch):
    """Broken always-on JSON must never weaken exclusivity or crash lease acquisition."""
    holder_pid = os.getpid() + 10003
    hermes_home = tmp_path / ".hermes"
    _seed_foreign_holder(monkeypatch, holder_pid, session_id="S-corrupt")
    backends = hermes_home / "desktop-ssh" / "always-on" / "backends"
    backends.mkdir(parents=True, exist_ok=True)
    (backends / "9148.json").write_text("{not-json", encoding="utf-8")

    lease, refusal = acquire("S-corrupt", surface="desktop")
    assert lease is None
    assert refusal.reason == SESSION_NOT_OWNED


def test_slot_refusal_unstages_images_on_session_owner_busy(monkeypatch):
    """_slot_refusal must clear staged images on SESSION_OWNER_BUSY to match Desktop's retry contract."""
    import threading
    from hermes_cli.active_sessions import ActiveSessionRefusal
    from tui_gateway import methods_prompt

    monkeypatch.setattr(
        methods_prompt,
        "_err",
        lambda rid, code, message, data=None: {
            "id": rid,
            "error": {"code": code, "message": message, **({"data": data} if data is not None else {})},
        },
        raising=False,
    )
    session = {"history_lock": threading.Lock(), "attached_images": [{"path": "/tmp/img.png"}]}
    refusal = ActiveSessionRefusal("draining", SESSION_OWNER_BUSY)
    reply = methods_prompt._slot_refusal("r1", "sid1", session, "hello", {}, refusal, internal_hosted_submit=False)
    assert reply["error"]["code"] == 4090
    assert reply["error"]["data"] == {"reason": SESSION_OWNER_BUSY}
    assert session["attached_images"] == []


def test_metadata_always_on_port_classifies_draining_after_port_wraparound(tmp_path, monkeypatch):
    """If 4 blue/green rolls overwrite backends/<port>.json with a newer PID while an older PID still drains,
    lease metadata ``always_on_port`` still classifies the holder as SESSION_OWNER_BUSY."""
    import json
    from hermes_cli import active_sessions
    from hermes_cli.active_sessions import _state_path, _write_entries

    old_pid = os.getpid() + 10020
    new_pid = os.getpid() + 10021
    hermes_home = tmp_path / ".hermes"
    _write_entries(
        _state_path(None),
        [
            {
                "lease_id": "foreign-wrap-1",
                "session_id": "S-wrap",
                "pid": old_pid,
                "surface": "desktop",
                "started_at": 1700000000.0,
                "updated_at": 1700000000.0,
                "track_liveness": True,
                "metadata": {"live_session_id": "foreign-live", "always_on_port": 9149},
            }
        ],
    )
    monkeypatch.setattr(active_sessions, "_pid_liveness", lambda pid, *a, **kw: True)
    # Port 9149 was reused by new_pid, so backends/9149.json and active.json both name new_pid.
    _write_always_on_state(hermes_home, port=9149, pid=new_pid, active_port=9149)
    always_on = hermes_home / "desktop-ssh" / "always-on"
    (always_on / "active.json").write_text(
        json.dumps({"port": 9149, "pid": new_pid, "warming": []}), encoding="utf-8"
    )

    lease, refusal = acquire("S-wrap", surface="desktop")
    assert lease is None
    assert refusal.reason == SESSION_OWNER_BUSY
    assert "port 9149" in str(refusal)


def test_lease_metadata_includes_always_on_port_when_set(monkeypatch):
    from hermes_cli import web_server_skew_exit as skew
    from tui_gateway import session_lifecycle

    monkeypatch.setattr(skew, "_ALWAYS_ON_PORT", None)
    assert session_lifecycle._lease_metadata("live-1") == {"live_session_id": "live-1"}

    monkeypatch.setattr(skew, "_ALWAYS_ON_PORT", 9148)
    assert session_lifecycle._lease_metadata("live-1") == {
        "live_session_id": "live-1",
        "always_on_port": 9148,
    }


def test_corrupt_zero_active_port_or_pid_fails_closed_to_not_owned(tmp_path, monkeypatch):
    """active.json with port<=0 or pid<=0 must normalize to None and never falsely classify as draining."""
    import json
    from hermes_cli import active_sessions
    from hermes_cli.active_sessions import _state_path, _write_entries

    holder_pid = os.getpid() + 10025
    hermes_home = tmp_path / ".hermes"
    _write_entries(
        _state_path(None),
        [
            {
                "lease_id": "foreign-zero-1",
                "session_id": "S-zero",
                "pid": holder_pid,
                "surface": "desktop",
                "started_at": 1700000000.0,
                "updated_at": 1700000000.0,
                "track_liveness": True,
                "metadata": {"live_session_id": "foreign-live", "always_on_port": 9149},
            }
        ],
    )
    monkeypatch.setattr(active_sessions, "_pid_liveness", lambda pid, *a, **kw: True)
    _write_always_on_state(hermes_home, port=9149, pid=holder_pid)
    always_on = hermes_home / "desktop-ssh" / "always-on"
    (always_on / "active.json").write_text(
        json.dumps({"port": 0, "pid": 0, "warming": []}), encoding="utf-8"
    )

    lease, refusal = acquire("S-zero", surface="desktop")
    assert lease is None
    assert refusal.reason == SESSION_NOT_OWNED
