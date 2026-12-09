"""Comprehensive tests for all host-local Aurora coordination repositories.

Exercises every repository exported in ``LOCAL_SERVED`` directly over ``LocalCoordination``:
- runtime Protocol conformance for all 12 repositories;
- strict laziness (instantiation and read-on-missing-DB create 0 files on disk);
- read-only handles refuse writes with ``PermanentStoreError`` and create 0 files;
- closed handles refuse further use with ``StoreUnavailable``;
- strictly NO ``sessions`` or ``messages`` tables and NO ``REFERENCES sessions`` foreign keys;
- full behavioral coverage across bindings, coordination (locks, turn leases, hygiene, handoffs,
  delegations, obligations, subagents), routing (index, fences, peers, Telegram DM topics),
  hosted rooms (all 6 repos), worker executions and profile identity rekey/purge.
"""
from __future__ import annotations

import os
import sqlite3
import time
import typing

import pytest

from persistence import (
    AuthorityRefusal,
    CapabilityUnsupported,
    DelegationId,
    FenceStale,
    PermanentStoreError,
    SessionId,
    StoreUnavailable,
)
from persistence.core.backend import PersistenceStore
from persistence.core.errors import HandoffUnsettled
from persistence.authority.bindings import NewApiBinding, NewSessionBinding, local_session_id
from persistence.authority.coordination import (
    HandoffStatus,
    OwnerStamp,
    RecordedOwner,
    RetryDue,
)
from persistence.authority.subagents import SubagentLimits, SubagentState, SubagentWrite
from tests.persistence.aurora.legacy._local import LocalCoordination
from tests.persistence.aurora.legacy._local_registry import LOCAL_SERVED
from persistence.conversation.sessions import TitleConflict
from persistence.core.fences import AuthorityEpoch, ExecutionGeneration
from persistence.gateway.hosted_rooms import (
    HostedMemberGuard,
    HostedOwnerClaim,
    HostedRoomRefusal,
    HostedTaskIdentity,
    RemoteRunIdentity,
    RemoteRunReceipt,
    ReplicaPage,
    RoomGrantClaims,
    RoomLinkRecord,
)
from persistence.gateway.routing import TOPIC_SCHEMA_META_KEY, TopicAlreadyLinked
from persistence.housekeeping.profile_identity import ProfileIdentityCollision
from persistence.workers.delegations import (
    WorkerDelegationChild,
    WorkerDelegationClaim,
    WorkerDelegationCompletion,
    WorkerDelegationDispatch,
)
from persistence.workers.executions import WorkerExecutionId, WorkerKind, WorkerStatus, WorkerTurnLease

EXPECTED_LOCAL_KEYS = frozenset({
    "state_meta",
    "bindings",
    "coordination",
    "routing",
    "hosted_rooms",
    "hosted_room_peers",
    "hosted_room_replicas",
    "hosted_room_driver",
    "hosted_room_policy",
    "hosted_room_attachments",
    "worker_executions",
    "profile_identity",
})


def _open_all(local: LocalCoordination) -> dict[str, object]:
    return {name: cls(local) for name, cls in LOCAL_SERVED.items()}


def _assert_no_sessions_schema(db_path) -> None:
    """Verify aurora-coordination.db NEVER creates a sessions/messages table or FK to sessions."""
    assert db_path.exists()
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name, COALESCE(sql, '') FROM sqlite_master WHERE type='table'"
        ).fetchall()
    names = {name for name, _ in rows}
    assert "sessions" not in names
    assert "messages" not in names
    for name, ddl in rows:
        lower = ddl.lower()
        assert "references sessions" not in lower, f"table {name} has FK to sessions: {ddl}"
        assert "references messages" not in lower, f"table {name} has FK to messages: {ddl}"


def test_registry_keys_protocol_conformance_and_laziness(tmp_path):
    assert frozenset(LOCAL_SERVED) == EXPECTED_LOCAL_KEYS
    home = tmp_path / "profile"
    local = LocalCoordination(home, read_only=False)
    repos = _open_all(local)
    try:
        hints = typing.get_type_hints(PersistenceStore)
        for name, repo in repos.items():
            proto = hints[name]
            assert isinstance(repo, proto), f"{name} ({type(repo).__name__}) does not satisfy {proto}"

        # Instantiation creates 0 files and does not even create home dir.
        assert not home.exists()

        # Pure reads on a missing DB create 0 files.
        assert repos["state_meta"].get("k") is None
        assert repos["bindings"].local_session_ids() == []
        assert repos["bindings"].boot_session_ids() == []
        assert repos["bindings"].api_binding(SessionId("missing")) is None
        assert repos["bindings"].declared_session("k") is None
        assert repos["coordination"].get_compression_lock_holder(session_id=SessionId("s1")) is None
        assert repos["coordination"].turn_lease_expires_at(session_id=SessionId("s1"), holder="h1") is None
        assert repos["coordination"].get_handoff(session_id=SessionId("s1")) is None
        assert repos["coordination"].list_pending_handoffs() == ()
        assert repos["coordination"].has_pending_handoffs() is False
        assert repos["coordination"].get_delegation(delegation_id=DelegationId("d1")) is None
        assert repos["coordination"].list_inflight_delegations() == ()
        assert repos["coordination"].has_replayable_completions() is False
        assert repos["coordination"].list_obligation_owners() == frozenset()
        assert repos["coordination"].get_subagent(subagent_id="sub1") is None
        assert repos["coordination"].has_owed_subagents() is False
        assert repos["coordination"].list_pinned_subagents(max_resumable=10) == ()
        assert repos["routing"].load_routing_entries() == {}
        assert repos["routing"].routing_entry_for_session("s1") is None
        assert repos["routing"].route_retired("agent:main:k", '{"session_id":"s1"}') is False
        assert repos["routing"].is_topic_mode_enabled(chat_id="c1", user_id="u1") is False
        assert repos["routing"].get_topic_binding(chat_id="c1", thread_id="t1") is None
        assert repos["routing"].is_session_linked_to_topic(session_id="s1") is False
        assert repos["routing"].session_for_origin(platform="telegram", chat_id="c1") is None
        assert repos["routing"].latest_session_for_peer(source="telegram", session_key="k") is None
        assert repos["hosted_rooms"].owner("room-1") is None
        assert repos["hosted_rooms"].owned_rooms() == frozenset()
        assert repos["hosted_rooms"].transport_binding("s1") is None
        assert repos["hosted_rooms"].member_homes(room_id="room-1", member_id="m1") == ()
        assert repos["worker_executions"].execution_session(execution_id=WorkerExecutionId("e1")) is None
        assert repos["worker_executions"].has_live_worker() is False
        assert not home.exists()
    finally:
        local.close()


def test_read_only_and_closed_enforcement(tmp_path):
    home = tmp_path / "ro-profile"
    ro = LocalCoordination(home, read_only=True)
    repos = _open_all(ro)
    try:
        with pytest.raises(PermanentStoreError):
            repos["state_meta"].set("k", "v")
        with pytest.raises(PermanentStoreError):
            repos["routing"].upsert_routing_entry("agent:main:k", '{"session_id":"s1"}')
        with pytest.raises(PermanentStoreError):
            repos["coordination"].try_acquire_turn_lease(session_id=SessionId("s1"), holder="h1")
        with pytest.raises(PermanentStoreError):
            repos["hosted_rooms"].ensure_room_member_session(session_id="s1", title="Room")
        with pytest.raises(PermanentStoreError):
            repos["worker_executions"].register(
                epoch=AuthorityEpoch(1), execution_id=WorkerExecutionId("e1"), session_id=SessionId("s1"),
                generation=ExecutionGeneration(0), kind=WorkerKind.COMPUTE, adoption_secret="secret-value",
            )
        with pytest.raises(PermanentStoreError):
            repos["profile_identity"].rekey_profile("a", "b")
        assert not home.exists()
    finally:
        ro.close()

    with pytest.raises(StoreUnavailable):
        repos["routing"].load_routing_entries()
    with pytest.raises(StoreUnavailable):
        repos["worker_executions"].has_live_worker()
    with pytest.raises(StoreUnavailable):
        repos["bindings"].local_session_ids()


def test_bindings_full_lifecycle(tmp_path):
    local = LocalCoordination(tmp_path, read_only=False)
    bindings = LOCAL_SERVED["bindings"](local)
    routing = LOCAL_SERVED["routing"](local)
    try:
        sid = local_session_id("prof-1", "user-1", "req-1")
        entry = {
            "session_id": sid,
            "session_key": "agent:prof-1:local:1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "origin": {"chat_id": sid, "profile": "prof-1"},
        }
        policy = {"source": "cli", "model": "m1", "cwd": "/tmp", "request_json": '{"prompt":"hi"}'}
        spec = NewSessionBinding(
            profile_id="prof-1",
            principal_id="user-1",
            request_id="req-1",
            session_id=sid,
            route="agent:prof-1:local:1",
            entry=entry,
            policy=policy,
            created_source="cli",
        )
        res = bindings.reserve(epoch=1, binding=spec, client_request={}, owner=None)
        assert res.created is True
        assert res.binding.session_id == sid
        assert res.binding.current_target == sid

        # Exact replay returns created=False
        replay = bindings.reserve(epoch=1, binding=spec, client_request={}, owner=None)
        assert replay.created is False
        assert replay.binding.session_id == sid

        # Readbacks
        assert bindings.receipt(sid).session_id == sid
        assert bindings.local_session_ids() == [sid]
        assert bindings.boot_session_ids() == [sid]
        marks = bindings.binding_marks(sid, lineage_of=sid)
        assert marks.policy is True and marks.legacy is False and marks.lineage_owner == sid
        assert bindings.validate_lineage(res.binding) == sid
        assert bindings.restorable(res.binding).session_id == sid
        assert bindings.compression_adoptable(res.binding) is False
        assert bindings.handoff_head(sid) == (sid, sid)

        # Reset target advances lineage & routing
        child_id = SessionId("local-child-2")
        child_entry = dict(entry, session_id=child_id)
        bindings.reset_target(epoch=2, parent_session_id=sid, entry=child_entry)
        assert bindings.lineage_owner(child_id) == sid
        assert bindings.conversation_ids(child_id) == [sid, child_id]
        assert bindings.target_has_history(sid) is True
        assert bindings.handoff_head(child_id) == (sid, child_id)
        assert len(bindings.list_lineages()) == 1

        # Stale epoch fenced!
        with pytest.raises(FenceStale):
            bindings.end_idle(epoch=1, session_id=sid, target_id=child_id, reason="idle_timeout")

        # Current epoch ends idle target
        assert bindings.end_idle(epoch=2, session_id=sid, target_id=child_id, reason="idle_timeout") == 1
        assert bindings.boot_session_ids() == []

        # API binding & declared key
        api_sid = SessionId("api-sess-1")
        api_entry = {
            "session_id": api_sid,
            "session_key": "agent:prof-1:api:1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "origin": {"user_id": "u1", "profile": "prof-1"},
        }
        api_spec = NewApiBinding(
            session_id=api_sid,
            route="agent:prof-1:api:1",
            storage_source="api_server",
            title=None,
            declared_key="conv-key-1",
            caller_key=None,
            origin={"user_id": "u1"},
            entry=api_entry,
            receipt={
                "profile_id": "prof-1",
                "session_id": api_sid,
                "route": "agent:prof-1:api:1",
                "entry": api_entry,
                "declared_key": "conv-key-1",
                "storage_source": "api_server",
            },
            started_at=100.0,
        )
        bindings.bind_api(epoch=2, binding=api_spec)
        # Idempotent rebind succeeds
        bindings.bind_api(epoch=2, binding=api_spec)
        got_api = bindings.api_binding(api_sid)
        assert got_api is not None
        assert got_api.declared_key == "conv-key-1"
        assert bindings.declared_session("conv-key-1") == api_sid

        # Conflicting declared key fails
        api_spec2 = NewApiBinding(
            session_id=SessionId("api-sess-2"),
            route="agent:prof-1:api:2",
            storage_source="api_server",
            title=None,
            declared_key="conv-key-1",
            caller_key=None,
            origin={"user_id": "u1"},
            entry=dict(api_entry, session_id="api-sess-2", session_key="agent:prof-1:api:2"),
            receipt={
                "profile_id": "prof-1",
                "session_id": "api-sess-2",
                "route": "agent:prof-1:api:2",
                "entry": dict(api_entry, session_id="api-sess-2", session_key="agent:prof-1:api:2"),
                "declared_key": "conv-key-1",
                "storage_source": "api_server",
            },
            started_at=101.0,
        )
        with pytest.raises(AuthorityRefusal) as exc:
            bindings.bind_api(epoch=2, binding=api_spec2)
        assert exc.value.reason == "admission_conflict"

        # Hand-off receipt release via peer move
        routing.record_session_peer(
            child_id, source="telegram", session_key="agent:prof-1:tg:99", chat_id="99", user_id="u1",
        )
        handed = bindings.release_handed_off_receipts(epoch=2, lanes=frozenset({"telegram"}))
        assert handed == {sid: (child_id, "telegram")}
        assert bindings.local_session_ids() == []

        _assert_no_sessions_schema(local.path)
    finally:
        local.close()


def test_coordination_all_subsystems(tmp_path):
    local = LocalCoordination(tmp_path, read_only=False)
    coord = LOCAL_SERVED["coordination"](local)
    try:
        sid = SessionId("sess-coord-1")
        holder = f"pid={os.getpid()}:turn=1"

        # 1. Compression lock
        assert coord.try_acquire_compression_lock(session_id=sid, holder=holder, ttl_seconds=60.0) is True
        assert coord.try_acquire_compression_lock(session_id=sid, holder="other", ttl_seconds=60.0) is False
        assert coord.get_compression_lock_holder(session_id=sid) == holder
        assert coord.refresh_compression_lock(session_id=sid, holder=holder, ttl_seconds=120.0) is True
        coord.release_compression_lock(session_id=sid, holder=holder)
        assert coord.get_compression_lock_holder(session_id=sid) is None

        # 2. Turn lease + handoff settlement check
        assert coord.try_acquire_turn_lease(session_id=sid, holder=holder, ttl_seconds=60.0) is True
        assert coord.try_acquire_turn_lease(session_id=sid, holder="other", ttl_seconds=60.0) is False
        exp1 = coord.turn_lease_expires_at(session_id=sid, holder=holder)
        assert exp1 is not None
        assert coord.refresh_turn_lease(session_id=sid, holder=holder, ttl_seconds=120.0) is True
        exp2 = coord.turn_lease_expires_at(session_id=sid, holder=holder)
        assert exp2 is not None and exp2 >= exp1

        with pytest.raises(HandoffUnsettled) as unsettled:
            coord.request_handoff(session_id=sid, platform="telegram", require_settled=True)
        assert unsettled.value.reason == "session_busy"

        coord.release_turn_lease(session_id=sid, holder=holder)
        assert coord.turn_lease_expires_at(session_id=sid, holder=holder) is None

        # 3. Hygiene streak
        assert coord.increment_hygiene_failure_streak(session_key="agent:p:k") == 1
        assert coord.increment_hygiene_failure_streak(session_key="agent:p:k") == 2
        coord.reset_hygiene_failure_streak(session_key="agent:p:k")
        assert coord.increment_hygiene_failure_streak(session_key="agent:p:k") == 1

        # 4. Handoffs
        assert coord.request_handoff(session_id=sid, platform="telegram", require_settled=True) is True
        assert coord.request_handoff(session_id=sid, platform="slack") is False  # already pending
        assert coord.has_pending_handoffs() is True
        assert len(coord.list_pending_handoffs()) == 1
        assert coord.claim_handoff(session_id=sid) is True
        assert coord.claim_handoff(session_id=sid) is False
        assert coord.reclaim_stale_running_handoffs(error="gateway restarted") == (sid,)
        assert coord.get_handoff(session_id=sid).state == HandoffStatus.FAILED
        assert coord.request_handoff(session_id=sid, platform="telegram") is True
        assert coord.fail_handoff(session_id=sid, error="nope", only_states=(HandoffStatus.RUNNING,)) is False
        coord.complete_handoff(session_id=sid)
        assert coord.get_handoff(session_id=sid).state == HandoffStatus.COMPLETED

        # 5. Delegation ledger
        now = time.time()
        owner = OwnerStamp(pid=os.getpid(), started_at=12345)
        did = DelegationId("del-1")
        coord.record_delegation_dispatch(
            delegation_id=did,
            origin_session="agent:p:k",
            origin_ui_session_id="ui-1",
            parent_session_id=sid,
            dispatched_at=now,
            owner=owner,
            task={"goal": "check"},
            origin_session_id=sid,
        )
        assert len(coord.list_inflight_delegations()) == 1
        coord.record_unit_child(delegation_id=did, entry={"task_index": 0, "summary": "part"})
        evt = {"type": "async_delegation", "delegation_id": did, "status": "completed"}
        coord.record_delegation_completion(
            delegation_id=did, state="completed", completed_at=now + 1, event=evt, result={"ok": True},
        )
        assert coord.has_replayable_completions() is True
        assert len(coord.take_replayable_completions()) == 1
        assert coord.claim_delivery(delegation_id=did, claim_id="c1") is True
        assert coord.claim_delivery(delegation_id=did, claim_id="c2") is False
        assert coord.defer_delivery(delegation_id=did, claim_id="c1") is True
        assert coord.claim_delivery(delegation_id=did, claim_id="c2") is True
        assert coord.complete_delivery(delegation_id=did, claim_id="c2") is True
        rec = coord.get_delegation(delegation_id=did)
        assert rec is not None and rec.delivery_state.value == "delivered"
        assert coord.get_admitted_completion(delegation_id=did) is not None
        assert coord.reopen_admitted_completion(delegation_id=did) is not None
        assert len(coord.list_finished_delegations(parent_session_id=sid, now=now + 10)) == 1
        coord.prune_delegation_ledger()

        # 6. Delivery obligations
        coord.record_delivery_obligation(
            obligation_id="ob-1",
            session_key="agent:p:tg:1",
            platform="telegram",
            chat_id="1",
            thread_id=None,
            content="hello",
            adapter_profile="p",
            owner=owner,
        )
        assert RecordedOwner(pid=owner.pid, started_at=owner.started_at) in coord.list_obligation_owners()
        coord.mark_obligation_attempting(obligation_id="ob-1")
        coord.mark_obligation_failed(obligation_id="ob-1", error="network timeout")
        cands = coord.list_runtime_retry_candidates("telegram", profile="p", owner=owner)
        assert len(cands) == 1
        due = [
            RetryDue(
                obligation_id=c.obligation_id,
                updated_at=c.updated_at,
                last_error=c.last_error,
                attempts=c.attempts,
                not_before=0.0,
            )
            for c in cands
        ]
        claimed = coord.sweep_failed_obligations_for_runtime("telegram", profile="p", owner=owner, due=due)
        assert len(claimed) == 1
        coord.mark_obligation_delivered(obligation_id="ob-1")

        # 7. Subagent ledger
        assert coord.put_subagent(
            subagent_id="sub-1",
            write=SubagentWrite(
                state=SubagentState.RESUMABLE,
                pinned=True,
                stop_cause="paused",
                owner_pid=owner.pid,
                owner_started_at=owner.started_at,
                document={"unit_id": did, "auto_promised": True, "auto_attempts": 0},
                expires_at=now + 3600,
            ),
            expected=None,
            limits=SubagentLimits(max_resumable=10, ttl_hours=24.0),
            now=now,
        ) is True
        assert coord.get_subagent(subagent_id="sub-1") is not None
        assert coord.has_owed_subagents() is True
        assert len(coord.list_pinned_subagents(max_resumable=10, now=now)) == 1
        assert coord.subagent_parent_superseded(parent_session_id=sid) is None
        auto = coord.claim_auto_resume(
            subagent_id="sub-1",
            expected_attempts=0,
            parent_session_id=sid,
            owner_pid=owner.pid,
            owner_started_at=owner.started_at,
            now=now + 1,
        )
        assert auto.record is not None
        assert coord.confirm_auto_start(subagent_id="sub-1") is None
        started = coord.start_auto_resumed_run(
            subagent_id="sub-1",
            write=SubagentWrite(
                state=SubagentState.RUNNING,
                pinned=True,
                stop_cause=None,
                owner_pid=owner.pid,
                owner_started_at=owner.started_at,
                document={"unit_id": did, "auto_promised": True, "auto_attempts": 1},
                expires_at=now + 3600,
            ),
            expected=auto.record,
            owner_pid=owner.pid,
            now=now + 2,
        )
        assert started.written is True and started.cancelled is None

        _assert_no_sessions_schema(local.path)
    finally:
        local.close()


def test_routing_index_fences_peers_and_topics_without_fk(tmp_path):
    local = LocalCoordination(tmp_path, read_only=False)
    routing = LOCAL_SERVED["routing"](local)
    state_meta = LOCAL_SERVED["state_meta"](local)
    try:
        # Routing index CRUD + scopes
        routing.upsert_routing_entry("agent:main:k1", '{"session_id":"s1"}', routing_scope="scope-a")
        routing.upsert_routing_entry("agent:main:k2", '{"session_id":"s2"}', routing_scope="scope-b")
        assert routing.load_routing_entries(routing_scope="scope-a") == {"agent:main:k1": '{"session_id":"s1"}'}
        assert routing.routing_entry_for_session("s2") == {"session_id": "s2"}

        # Retirement fence drops matching routes & blocks re-upsert
        routing.fence_retired_routes(["s1"], namespace="main")
        assert routing.load_routing_entries(routing_scope="scope-a") == {}
        assert routing.route_retired("agent:main:k1", '{"session_id":"s1"}') is True
        skipped = routing.replace_routing_entries(
            {"agent:main:k1": '{"session_id":"s1"}', "agent:main:k3": '{"session_id":"s3"}'},
            routing_scope="scope-a",
        )
        assert skipped == {"agent:main:k1"}
        assert routing.load_routing_entries(routing_scope="scope-a") == {"agent:main:k3": '{"session_id":"s3"}'}
        assert routing.sweep_routing_entries_for_sessions(["s3"]) == 1

        # Routing peers (no sessions table!)
        routing.record_session_peer(
            "peer-sess-1",
            source="telegram",
            user_id="u42",
            session_key="agent:default:tg:100",
            chat_id="100",
            chat_type="dm",
            thread_id="7",
            display_name="Alice",
        )
        assert routing.session_for_origin(platform="TELEGRAM", chat_id="100", thread_id="7", user_id="u42") == "peer-sess-1"
        rec = routing.latest_session_for_peer(source="telegram", session_key="agent:default:tg:100")
        assert rec is not None and rec.session.session_id == "peer-sess-1"

        # Telegram DM topics with arbitrary remote session_id (NO FK error!)
        routing.enable_topic_mode(chat_id="100", user_id="u42", profile_name="default", has_topics_enabled=True)
        assert state_meta.get(TOPIC_SCHEMA_META_KEY) == "3"
        assert routing.is_topic_mode_enabled(chat_id="100", user_id="u42") is True
        assert routing.bind_topic(
            chat_id="100", thread_id="7", user_id="u42",
            session_key="agent:default:tg:100:7", session_id="remote-aurora-session-1",
        ) is True
        assert routing.is_session_linked_to_topic(session_id="remote-aurora-session-1") is True
        binding = routing.get_topic_binding(chat_id="100", thread_id="7")
        assert binding is not None and binding.session_id == "remote-aurora-session-1"
        assert routing.get_topic_binding_for_session(session_id="remote-aurora-session-1") == binding

        # CAS mismatch returns False
        assert routing.bind_topic(
            chat_id="100", thread_id="7", user_id="u42",
            session_key="agent:default:tg:100:7", session_id="remote-aurora-session-2",
            expected_session_id="wrong-id",
        ) is False

        # Already linked raises TopicAlreadyLinked unless move_session=True
        with pytest.raises(TopicAlreadyLinked):
            routing.bind_topic(
                chat_id="100", thread_id="8", user_id="u42",
                session_key="agent:default:tg:100:8", session_id="remote-aurora-session-1",
            )
        assert routing.bind_topic(
            chat_id="100", thread_id="8", user_id="u42",
            session_key="agent:default:tg:100:8", session_id="remote-aurora-session-1",
            move_session=True,
        ) is True
        assert routing.delete_topic_binding(chat_id="100", thread_id="8") == 1
        assert routing.is_topic_mode_enabled(chat_id="100", user_id="u42") is False

        with pytest.raises(ValueError):
            routing.never_active_keyed_sessions(older_than_days=-1)

        _assert_no_sessions_schema(local.path)
    finally:
        local.close()


def test_hosted_rooms_all_six_repositories(tmp_path):
    local = LocalCoordination(tmp_path, read_only=False)
    rooms = LOCAL_SERVED["hosted_rooms"](local)
    peers = LOCAL_SERVED["hosted_room_peers"](local)
    replicas = LOCAL_SERVED["hosted_room_replicas"](local)
    driver = LOCAL_SERVED["hosted_room_driver"](local)
    policy = LOCAL_SERVED["hosted_room_policy"](local)
    attachments = LOCAL_SERVED["hosted_room_attachments"](local)
    try:
        now = 1_700_000_000.0
        members = [{"member_id": "m1", "profile": "default", "display_name": "Bot One"}]
        created = rooms.create_room(
            placement="profile",
            room_id="room-alpha",
            name="Alpha Room",
            members=members,
            authority_gateway_id="gw-1",
            owner=HostedOwnerClaim(epoch=1, actor="owner-1", rule=None),
            now=now,
        )
        assert created["room_id"] == "room-alpha"
        assert rooms.owner("room-alpha") == "owner-1"
        assert "room-alpha" in rooms.owned_rooms()

        # Transport & member session without sessions table
        rooms.bind_transport(epoch=1, session_id="room-s1", binding="native:1")
        assert rooms.transport_binding("room-s1") == "native:1"
        assert rooms.ensure_room_member_session(session_id="room-s1", title="Alpha Chat") == "room-s1"
        assert rooms.ensure_room_member_session(session_id="room-s1", title="Alpha Chat") == "room-s1"
        with pytest.raises(HostedRoomRefusal):
            rooms.ensure_room_member_session(session_id="room-s2", title="Alpha Chat")
        rooms.label_room_session(epoch=1, session_id="room-s2", title="Beta Chat")
        with pytest.raises(TitleConflict):
            rooms.label_room_session(epoch=1, session_id="room-s1", title="Beta Chat")
        rooms.record_member_home(room_id="room-alpha", member_id="m1", home="home-a")
        assert rooms.member_homes(room_id="room-alpha", member_id="m1") == ("home-a",)

        # Append event & member authorization
        ev = rooms.append_event(
            placement="profile",
            room_id="room-alpha",
            event_id="ev-1",
            kind="message.user",
            actor={"kind": "user", "id": "u1"},
            payload={"thread_id": "th-1", "content": "hello"},
            authority_gateway_id="gw-1",
            authority_epoch=1,
            now=now + 1,
        )
        assert ev["seq"] == 1
        assert rooms.member_authorized(
            HostedMemberGuard(
                room_id="room-alpha", owner="owner-1", gateway_id="gw-1",
                authority_epoch=1, member_id="m1", profile="default", home_current=True,
            ),
            epoch=1,
            operation="submit",
        ) is True

        # Peers
        peers.upsert_room_link_record(
            placement="profile",
            record=RoomLinkRecord(
                room_id="room-alpha", member_id="m1", target_url="https://peer.example",
                target_profile="default", grant="tok.sig", catalog_json="{}",
                cancellation_scope_id="cs-1", trace_id="tr-1", transport_security="tls",
                status="ready", updated_at=now,
            ),
            max_links=10,
        )
        assert len(peers.list_room_link_records(placement="profile")) == 1
        peers.reserve_peer_room(
            placement="profile",
            claims=RoomGrantClaims(
                room_id="room-alpha", home_install_id="inst-1", authority_gateway_id="gw-1",
                authority_epoch=1, member_id="m1", target_install_id="inst-2",
                target_profile="default", issued_at=now,
            ),
            expires_at=now + 3600,
            now=now,
        )
        rr = RemoteRunReceipt(
            room_id="room-alpha", home_install_id="inst-1", authority_gateway_id="gw-1",
            authority_epoch=1, member_id="m1", target_install_id="inst-2",
            target_profile="default", task_id="t1", execution_generation=1,
            run_id="run-1", session_id="s-remote",
        )
        peers.upsert_remote_run_receipt(placement="profile", receipt=rr, now=now)
        got_rr = peers.remote_run_receipt(
            placement="profile",
            identity=RemoteRunIdentity(
                room_id="room-alpha", home_install_id="inst-1", authority_gateway_id="gw-1",
                authority_epoch=1, member_id="m1", target_install_id="inst-2",
                target_profile="default", task_id="t1", execution_generation=1,
            ),
        )
        assert got_rr is not None and got_rr["run_id"] == "run-1"

        # Replicas
        events_page = rooms.read_events(placement="profile", room_id="room-alpha")
        replicas.ingest_page(
            placement="profile",
            room_id="room-beta",
            room_name="Beta Room",
            members_json="[]",
            page=ReplicaPage(
                authority_gateway_id="gw-1",
                authority_epoch=1,
                events=tuple(events_page["events"]),
                latest_seq=1,
            ),
            now=now + 2,
        )
        rep = replicas.replica_state(placement="profile", room_id="room-beta")
        assert rep is not None and rep["last_seq"] == 1

        # Driver
        lease = driver.acquire_lease(
            placement="profile", room_id="room-alpha", gateway_id="gw-1",
            authority_epoch=1, process_generation="pg-1", ttl_seconds=60.0, now=now + 3,
        )
        task_id = HostedTaskIdentity(room_id="room-alpha", task_id="task-1", thread_id="th-1", turn_id="turn-1")
        admitted = driver.admit_task(
            task_id,
            placement="profile",
            payload={"target_profile": "default", "source_event_seq": 1, "prompt": "hi"},
            now=now + 4,
        )
        assert admitted["status"] == "queued"
        attempt = driver.start_task(task_id, lease, placement="profile", expected_cancel_generation=0, now=now + 5)
        settled = driver.settle_task(
            attempt,
            placement="profile",
            settlement_id="set-1",
            status="settled",
            result={"reply": "done"},
            now=now + 6,
        )
        assert settled["status"] == "settled"

        # Policy
        snap = policy.snapshot(placement="profile", room_id="room-alpha", latest_seq=1)
        assert snap.through_seq == 1
        assert policy.publication_exists(
            placement="profile", room_id="room-alpha", task_id="task-1", status="settled", execution_generation=1,
        ) is False

        # Attachments
        put_res = attachments.put(
            placement="profile",
            room_id="room-alpha",
            upload_id="up-1",
            kind="file",
            name="note.txt",
            mime="text/plain",
            data=b"hello attachment",
            now=now + 7,
        )
        att_id = str(put_res["attachment_id"])
        manifest = [{"attachment_id": att_id, "kind": "file", "name": "note.txt", "mime": "text/plain", "size": 16}]
        attachments.commit_message_with_receipt(
            placement="profile",
            room_id="room-alpha",
            event_id="ev-att",
            manifest=manifest,
            recipient_member_ids=["m1"],
            viewer_access=True,
            now=now + 8,
        )
        rooms.append_event(
            placement="profile",
            room_id="room-alpha",
            event_id="ev-att",
            kind="message.user",
            actor={"kind": "user", "id": "u1"},
            payload={"thread_id": "th-1", "content": "see file", "attachments": manifest},
            authority_gateway_id="gw-1",
            authority_epoch=1,
            now=now + 8.5,
        )
        got_att = attachments.read(
            placement="profile",
            room_id="room-alpha",
            attachment_id=att_id,
            recipient_member_id="m1",
            event_id="ev-att",
            now=now + 9,
        )
        assert got_att.data == b"hello attachment"

        _assert_no_sessions_schema(local.path)
    finally:
        local.close()


def test_worker_executions_and_receipts(tmp_path):
    local = LocalCoordination(tmp_path, read_only=False)
    workers = LOCAL_SERVED["worker_executions"](local)
    try:
        epoch = AuthorityEpoch(1)
        eid = WorkerExecutionId("exec-1")
        sid = SessionId("remote-sess-1")
        gen = ExecutionGeneration(0)

        rec = workers.register(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen,
            kind=WorkerKind.COMPUTE, adoption_secret="super-secret-token",
        )
        assert rec.status == WorkerStatus.REGISTERED
        assert workers.has_live_worker() is True
        assert workers.execution_session(execution_id=eid) == sid

        # Verify claim + adopt
        verified = workers.verify_claim(
            execution_id=eid, session_id=sid, generation=gen, adoption_secret="super-secret-token",
        )
        assert verified.execution_id == eid
        with pytest.raises(AuthorityRefusal) as bad_sec:
            workers.verify_claim(execution_id=eid, session_id=sid, generation=gen, adoption_secret="wrong")
        assert bad_sec.value.reason == "permission_denied"

        adopted = workers.adopt(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, adoption_secret="super-secret-token",
        )
        assert adopted.status == WorkerStatus.RUNNING

        # Receipted turn lease + exact retry replay + conflict detection
        lease = WorkerTurnLease(holder=f"pid={os.getpid()}:turn=1", ttl_seconds=60.0)
        assert workers.acquire_turn_lease(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=1, lease=lease,
        ) is True
        # Exact replay returns stored result
        assert workers.acquire_turn_lease(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=1, lease=lease,
        ) is True
        # Different payload at same sequence -> admission_conflict
        with pytest.raises(AuthorityRefusal) as conflict:
            workers.acquire_turn_lease(
                epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=1,
                lease=WorkerTurnLease(holder="other", ttl_seconds=60.0),
            )
        assert conflict.value.reason == "admission_conflict"
        # Renew & cleanup
        assert workers.renew_turn_lease(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=2, lease=lease,
        ) is True
        workers.cleanup_turn_lease(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=3,
            target_session_id=sid, holder=lease.holder,
        )

        # Compression lock via worker
        assert workers.acquire_compression_lock(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=4, lease=lease,
        ) is True
        assert workers.compression_lock_holder(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=5,
        ) == lease.holder

        # Reserve child execution (no sessions table!)
        child_res = workers.reserve_child(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=6,
            secret="child-secret-1234567890", profile_id="default", pid=os.getpid(), birth=1.0,
            principal="user-1", max_concurrent_children=4, max_spawn_depth=2,
        )
        assert child_res.child is not None
        assert workers.execution_session(execution_id=child_res.child.execution_id) == child_res.child.session_id

        # Delegation ledger through worker
        now = time.time()
        workers.dispatch_delegation(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=7,
            dispatch=WorkerDelegationDispatch(
                delegation_id=DelegationId("wdel-1"),
                task={"goal": "run"},
                dispatched_at=now,
                session_key="agent:default:k",
                parent_session_id=sid,
                origin_ui_session_id=sid,
                origin_session_id=sid,
            ),
            worker_pid=os.getpid(), worker_birth=1.0, owner_started_at=100,
        )
        workers.record_delegation_child(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=8,
            child=WorkerDelegationChild(delegation_id=DelegationId("wdel-1"), entry={"task_index": 0, "ok": True}),
            worker_pid=os.getpid(), worker_birth=1.0,
        )
        workers.complete_delegation(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=9,
            completion=WorkerDelegationCompletion(
                event={
                    "type": "async_delegation", "delegation_id": "wdel-1", "status": "completed",
                    "completed_at": now + 1, "session_key": "agent:default:k", "parent_session_id": sid,
                    "origin_ui_session_id": sid, "origin_session_id": sid,
                },
                result={"done": True},
            ),
            worker_pid=os.getpid(), worker_birth=1.0,
        )
        assert workers.pending_delegation_event(execution_id=eid, session_id=sid, delegation_id="wdel-1") is not None
        assert workers.claim_delegation_delivery(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=10,
            claim=WorkerDelegationClaim(delegation_id=DelegationId("wdel-1"), claim_id="wc-1"),
            worker_pid=os.getpid(), worker_birth=1.0,
        ) is True
        assert workers.ack_delegation_delivery(
            epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=11,
            claim=WorkerDelegationClaim(delegation_id=DelegationId("wdel-1"), claim_id="wc-1"),
            worker_pid=os.getpid(), worker_birth=1.0,
        ) is True

        # Remote-only worker verbs refuse explicitly
        with pytest.raises(CapabilityUnsupported):
            workers.record_usage(
                epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=12, input_tokens=5,
            )
        with pytest.raises(CapabilityUnsupported):
            workers.persist_operation(
                epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=12,
                operation="transcript.append", payload={"messages": []},
            )

        # Finish retires both worker and its live child!
        workers.finish(epoch=epoch, execution_id=eid, session_id=sid, generation=gen, sequence=12)
        assert workers.has_live_worker() is False

        _assert_no_sessions_schema(local.path)
    finally:
        local.close()


def test_profile_identity_rekey_collision_and_purge(tmp_path):
    local = LocalCoordination(tmp_path, read_only=False)
    routing = LOCAL_SERVED["routing"](local)
    coord = LOCAL_SERVED["coordination"](local)
    bindings = LOCAL_SERVED["bindings"](local)
    identity = LOCAL_SERVED["profile_identity"](local)
    try:
        # Seed routing, obligations, topics and receipts under profile "alpha"
        routing.upsert_routing_entry(
            "agent:alpha:tg:1",
            '{"session_id":"s1","session_key":"agent:alpha:tg:1","origin":{"profile":"alpha"}}',
        )
        routing.enable_topic_mode(chat_id="c1", user_id="u1", profile_name="alpha")
        routing.bind_topic(
            chat_id="c1", thread_id="t1", user_id="u1",
            session_key="agent:alpha:tg:1", session_id="s1", profile_name="alpha",
        )
        coord.record_delivery_obligation(
            obligation_id="ob-a", session_key="agent:alpha:tg:1", platform="telegram",
            chat_id="c1", thread_id="t1", content="hi", adapter_profile="alpha",
            owner=OwnerStamp(pid=os.getpid(), started_at=99),
        )
        sid = local_session_id("alpha", "u1", "req-a")
        entry = {
            "session_id": sid,
            "session_key": "agent:alpha:local:1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "origin": {"chat_id": sid, "profile": "alpha"},
        }
        bindings.reserve(
            epoch=1,
            binding=NewSessionBinding(
                profile_id="alpha", principal_id="u1", request_id="req-a", session_id=sid,
                route="agent:alpha:local:1", entry=entry,
                policy={"source": "cli", "model": None, "cwd": None, "request_json": "{}"},
                created_source="cli",
            ),
            client_request={},
            owner=None,
        )

        # Collision detection BEFORE any write
        routing.upsert_routing_entry("agent:beta:tg:1", '{"session_id":"s-beta"}')
        with pytest.raises(ProfileIdentityCollision):
            identity.rekey_profile("alpha", "beta")
        # Nothing rewritten on collision
        assert "agent:alpha:tg:1" in routing.load_routing_entries()

        # Rekey alpha -> gamma succeeds atomically
        counts = identity.rekey_profile("alpha", "gamma")
        assert counts.gateway_routing == 2  # tg:1 and local:1
        assert counts.delivery_obligations_adapter_profile == 1
        assert counts.delivery_obligations_session_key == 1
        assert counts.telegram_dm_topic_mode_profile_name == 1
        assert counts.telegram_dm_topic_bindings_profile_name == 1
        assert counts.telegram_dm_topic_bindings_session_key == 1
        assert counts.local_policy_receipts == 1
        assert counts.sessions_profile_name is None  # no sessions table!
        assert "sessions_profile_name" not in counts.as_dict()
        assert bindings.receipt(sid).route == "agent:gamma:local:1"

        # Purge gamma deletes routing/topics and terminalizes pending obligation
        purged = identity.purge_profile("gamma")
        assert purged.gateway_routing == 2
        assert purged.delivery_obligations == 1
        assert purged.telegram_dm_topic_mode == 1
        assert purged.telegram_dm_topic_bindings == 1
        assert routing.get_topic_binding(chat_id="c1", thread_id="t1", profile_name="gamma") is None
        # Idempotent second purge
        purged2 = identity.purge_profile("gamma")
        assert purged2.gateway_routing == 0
        assert purged2.delivery_obligations == 0

        _assert_no_sessions_schema(local.path)
    finally:
        local.close()


def test_aurora_validate_lineage_accepts_json_legacy_binding_and_rejects_mismatch(tmp_path) -> None:
    """``validate_lineage`` accepts JSON ``gateway.local_legacy.v1:*`` records written by ``local_migration``."""
    import json
    from tests.persistence.aurora.legacy._bindings import AuroraBindings, ensure_binding_tables
    from persistence.authority.metadata_keys import LEGACY_PREFIX

    local = LocalCoordination(tmp_path / "aurora-coordination.db", read_only=False)
    try:
        bindings = AuroraBindings(local)
        legacy_sid = SessionId("local-legacy-abc123")
        entry = {
            "session_id": legacy_sid,
            "session_key": "agent:default:local:legacy1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "origin": {"chat_id": legacy_sid, "profile": "default"},
        }
        spec = NewSessionBinding(
            profile_id="/home/ubuntu/.hermes",
            principal_id="uid:1000",
            request_id="req-legacy-1",
            session_id=legacy_sid,
            route="agent:default:local:legacy1",
            entry=entry,
            policy={"source": "cli", "model": None, "cwd": None, "request_json": "{}"},
            created_source="cli",
            legacy_session_id=legacy_sid,
        )
        local.write(
            lambda conn: conn.execute(
                "INSERT INTO state_meta(key, value) VALUES (?, ?)",
                (
                    LEGACY_PREFIX + legacy_sid,
                    json.dumps(
                        {
                            "legacy_session_id": legacy_sid,
                            "principal_id": "uid:1000",
                            "profile_id": "/home/ubuntu/.hermes",
                            "session_id": legacy_sid,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                ),
            ),
            setup=ensure_binding_tables,
        )
        res = bindings.reserve(epoch=1, binding=spec, client_request={}, owner=None)
        assert res.created is True
        assert bindings.validate_lineage(res.binding) == legacy_sid

        local.write(
            lambda conn: conn.execute(
                "UPDATE state_meta SET value = ? WHERE key = ?",
                (legacy_sid, LEGACY_PREFIX + legacy_sid),
            ),
            setup=ensure_binding_tables,
        )
        assert bindings.validate_lineage(res.binding) == legacy_sid

        local.write(
            lambda conn: conn.execute(
                "UPDATE state_meta SET value = ? WHERE key = ?",
                (
                    json.dumps(
                        {
                            "legacy_session_id": legacy_sid,
                            "principal_id": "uid:9999",
                            "profile_id": "/home/ubuntu/.hermes",
                            "session_id": legacy_sid,
                        }
                    ),
                    LEGACY_PREFIX + legacy_sid,
                ),
            ),
            setup=ensure_binding_tables,
        )
        with pytest.raises(AuthorityRefusal):
            bindings.validate_lineage(res.binding)

        local.write(
            lambda conn: conn.execute(
                "UPDATE state_meta SET value = ? WHERE key = ?",
                ("{corrupt-json", LEGACY_PREFIX + legacy_sid),
            ),
            setup=ensure_binding_tables,
        )
        with pytest.raises(AuthorityRefusal):
            bindings.validate_lineage(res.binding)
    finally:
        local.close()

def test_default_local_pinned_method_preserves_inherited_store_boundary(tmp_path):
    from tests.persistence.aurora.legacy._local import LocalCoordination
    local = LocalCoordination(tmp_path, read_only=False)
    coord = LOCAL_SERVED["coordination"](local)
    try:
        outcome = ('ok', coord.list_pinned_subagents(max_resumable=4))
    except CapabilityUnsupported as exc:
        outcome = ('error', type(exc).__name__)
    assert outcome == ('ok', ())
    local.close()

def test_default_local_missing_assignment_refuses_not_none(tmp_path):
    local = LocalCoordination(tmp_path, read_only=False)
    workers = LOCAL_SERVED['worker_executions'](local)
    with pytest.raises(AuthorityRefusal) as error:
        workers.verify_claim(execution_id='absent', session_id='sid', generation=2,
                             adoption_secret='owned-adoption-secret')
    assert error.value.reason == 'not_found'
    assert not local.path.exists()
    local.close()