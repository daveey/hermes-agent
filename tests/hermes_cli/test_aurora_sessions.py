"""Unit tests for Aurora Sessions Cutover (hermes_cli/aurora_sessions.py, SessionDB write-through, and web_routers)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from hermes_cli import aurora_sessions
from hermes_cli.web_routers import profiles as profiles_router
from hermes_cli.web_routers import sessions as sessions_router
from hermes_state import SessionDB
from tests.hermes_cli._fake_aurora_cp import _FakeControlPlane, _sample_cp_session


def _make_request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/sessions/test/messages",
        "headers": raw_headers,
        "query_string": b"",
    }
    return Request(scope)


@pytest.fixture
def fake_cp(monkeypatch):
    cp = _FakeControlPlane()
    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    yield cp
    aurora_sessions.set_http_client_for_tests(None)
    client.close()


def test_feature_flag_gating_disables_all_aurora_calls(monkeypatch):
    cp = _FakeControlPlane()
    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    try:
        monkeypatch.delenv("HERMES_AURORA_SESSIONS", raising=False)
        assert aurora_sessions.is_aurora_sessions_enabled() is False
        assert aurora_sessions.sync_upsert_session("s1", title="x") is False
        assert aurora_sessions.sync_append_message("s1", role="user", content="hi") is False
        assert aurora_sessions.sync_delete_session("s1") is False
        assert cp.requests == []
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        client.close()


def test_session_db_write_through_all_mutations(fake_cp, tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("s_wt_1", source="desktop", model="gpt-5", cwd="/tmp/work")
        assert "s_wt_1" in fake_cp.sessions
        assert fake_cp.sessions["s_wt_1"]["model"] == "gpt-5"

        db.append_message("s_wt_1", role="user", content="Hello from write-through", message_uid="u_wt_1")
        assert len(fake_cp.messages["s_wt_1"]) == 1
        assert fake_cp.messages["s_wt_1"][0]["content"] == "Hello from write-through"
        assert fake_cp.messages["s_wt_1"][0]["channel"] == "chat"

        # Lifecycle message classification on write-through
        db.append_message("s_wt_1", role="user", content="[kanban] Card done", message_uid="u_wt_2")
        assert fake_cp.messages["s_wt_1"][1]["channel"] == "lifecycle"

        # Title, pin, archive, mute, end, reopen
        assert db.set_session_title("s_wt_1", "Cutover Verified") is True
        assert fake_cp.sessions["s_wt_1"]["title"] == "Cutover Verified"

        assert db.set_session_pinned("s_wt_1", True) is True
        assert fake_cp.sessions["s_wt_1"]["pinned"] is True

        assert db.set_session_archived("s_wt_1", True) is True
        assert fake_cp.sessions["s_wt_1"]["archived"] is True

        assert db._set_lineage_column("muted", "s_wt_1", 1) is True
        assert fake_cp.sessions["s_wt_1"]["muted"] is True

        db.end_session("s_wt_1", "user_exit")
        assert fake_cp.sessions["s_wt_1"]["ended_at"] is not None

        db.reopen_session("s_wt_1")
        assert fake_cp.sessions["s_wt_1"]["ended_at"] is None

        # Delete write-through
        assert db.delete_session("s_wt_1") is True
        assert "s_wt_1" not in fake_cp.sessions
    finally:
        db.close()


def test_session_db_write_through_never_fails_local_sqlite_when_aurora_down(fake_cp, tmp_path):
    fake_cp.fail_writes = True
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("s_resilient", source="desktop")
        msg_id = db.append_message("s_resilient", role="user", content="Must still save locally")
        assert msg_id > 0
        assert db.get_session("s_resilient") is not None
        assert db.set_session_title("s_resilient", "Local Still Works") is True
        assert db.get_session_title("s_resilient") == "Local Still Works"
    finally:
        db.close()


def test_web_router_get_sessions_serves_from_aurora_without_touching_sqlite(fake_cp, monkeypatch):
    fake_cp.sessions["s1"] = _sample_cp_session("s1", profile_name="default", title="Active Default", pinned=True)
    fake_cp.sessions["s2"] = _sample_cp_session("s2", profile_name="default", title="Archived Default", archived=True)
    fake_cp.sessions["s3"] = _sample_cp_session("s3", profile_name="bb-tuner", title="Other Profile")

    def _forbid_sqlite(*args, **kwargs):
        raise AssertionError("SQLite must not be opened when Aurora is healthy")

    monkeypatch.setattr(sessions_router, "_open_session_db_for_profile", _forbid_sqlite)
    monkeypatch.setattr(sessions_router, "_session_db_path_for_profile", _forbid_sqlite)
    monkeypatch.setattr(sessions_router, "_cron_default_profile", lambda: "default")
    monkeypatch.setattr(sessions_router, "_history_profile_home", lambda p: None)
    monkeypatch.setattr(sessions_router, "stamp_automated", lambda rows, home: rows)
    for ann in (
        "annotate_kanban_activity", "annotate_goal_activity", "annotate_cron_activity",
        "annotate_background_activity", "annotate_turn_activity", "annotate_subagent_activity",
        "annotate_review_wait",
    ):
        monkeypatch.setattr(sessions_router, ann, lambda rows, **kw: rows)

    res = sessions_router.get_sessions(limit=20, offset=0, archived="exclude", order="recent", profile=None)
    assert res["total"] == 1
    assert [s["id"] for s in res["sessions"]] == ["s1"]
    row = res["sessions"][0]
    assert row["profile"] == "default"
    assert row["is_default_profile"] is True
    assert row["pinned"] is True
    assert row["archived"] is False
    assert isinstance(row["started_at"], float)
    assert isinstance(row["last_active"], float)
    assert row["preview"] == "Hello Aurora"
    assert row["model_provider"] == "anthropic"


def test_web_router_profiles_sessions_serves_all_profiles_with_profile_totals(fake_cp, monkeypatch):
    fake_cp.sessions["s_def"] = _sample_cp_session("s_def", profile_name="default", title="Default Chat")
    fake_cp.sessions["s_bb"] = _sample_cp_session("s_bb", profile_name="bb-tuner", title="BB Tuner Chat")
    fake_cp.sessions["s_cron"] = _sample_cp_session("s_cron", profile_name="default", source="cron", title="Cron")

    def _forbid_sqlite(*args, **kwargs):
        raise AssertionError("SQLite must not be opened when Aurora is healthy")

    monkeypatch.setattr(profiles_router, "_read_profile_db", _forbid_sqlite)
    monkeypatch.setattr(profiles_router, "_profile_targets", lambda label: [])
    for ann in (
        "annotate_kanban_activity", "annotate_goal_activity", "annotate_cron_activity",
        "annotate_background_activity", "annotate_turn_activity", "annotate_subagent_activity",
        "annotate_review_wait",
    ):
        monkeypatch.setattr(profiles_router, ann, lambda rows, **kw: rows)

    res = profiles_router.get_profiles_sessions(
        limit=20, offset=0, archived="exclude", order="recent", profile="all", exclude_sources="cron"
    )
    assert res["total"] == 2
    assert res["profile_totals"] == {"default": 1, "bb-tuner": 1}
    assert {s["id"] for s in res["sessions"]} == {"s_def", "s_bb"}
    assert res["errors"] == []
    assert res["storage"] == {}


def test_web_router_detail_and_messages_and_delta_from_aurora(fake_cp, monkeypatch):
    fake_cp.sessions["s_det"] = _sample_cp_session("s_det", profile_name="default", title="Detail Session")
    fake_cp.messages["s_det"] = [
        {
            "id": 10,
            "message_uid": "m10",
            "session_id": "s_det",
            "role": "user",
            "channel": "chat",
            "content": "First question",
            "tool_name": None,
            "tool_call_id": None,
            "tool_calls": None,
            "attachments": [],
            "token_count": 5,
            "finish_reason": None,
            "created_at": "2026-11-30T08:00:00+00:00",
            "metadata": {},
        },
        {
            "id": 11,
            "message_uid": "m11",
            "session_id": "s_det",
            "role": "assistant",
            "channel": "chat",
            "content": "First answer",
            "tool_name": None,
            "tool_call_id": None,
            "tool_calls": None,
            "attachments": [],
            "token_count": 8,
            "finish_reason": "stop",
            "created_at": "2026-11-30T08:00:05+00:00",
            "metadata": {"reasoning": "Thought carefully"},
        },
    ]

    def _forbid_sqlite(*args, **kwargs):
        raise AssertionError("SQLite must not be opened when Aurora is healthy")

    monkeypatch.setattr(sessions_router, "_with_db", _forbid_sqlite)
    monkeypatch.setattr(sessions_router, "_serving_profile", lambda p: p or "default")
    monkeypatch.setattr(sessions_router, "_history_profile_home", lambda p: None)
    monkeypatch.setattr(sessions_router, "annotate_kanban_activity", lambda rows, **kw: rows)

    detail = sessions_router._session_detail_read("s_det", profile=None)
    assert detail["id"] == "s_det"
    assert detail["title"] == "Detail Session"
    assert detail["_lineage_ids"] == ["s_det"]

    with pytest.raises(HTTPException) as exc_404:
        sessions_router._session_detail_read("missing_id", profile=None)
    assert exc_404.value.status_code == 404

    req = _make_request()
    page = asyncio.run(
        sessions_router.get_session_messages(
            req, "s_det", profile=None, limit=50, offset=0, order="latest",
            include_compacted=False, inline_images=True, after_id=None,
        )
    )
    assert page["session_id"] == "s_det"
    assert [m["id"] for m in page["messages"]] == [10, 11]
    assert page["messages"][1]["reasoning"] == "Thought carefully"
    assert page["pagination"]["returned"] == 2

    delta = asyncio.run(
        sessions_router.get_session_messages(
            req, "s_det", profile=None, limit=50, offset=0, order=None,
            include_compacted=False, inline_images=True, after_id=10,
        )
    )
    assert delta["delta"]["anchor_found"] is True
    assert delta["delta"]["has_more"] is False
    assert [m["id"] for m in delta["messages"]] == [11]


def test_web_router_graceful_fallback_to_sqlite_when_aurora_errors(fake_cp, monkeypatch, tmp_path):
    fake_cp.fail_reads = True
    db_path = tmp_path / "state.db"
    db = SessionDB(db_path=db_path)
    try:
        # Write locally with Aurora writes failing too — local DB still has the row
        fake_cp.fail_writes = True
        db.create_session("s_fallback", source="desktop")
        db.set_session_title("s_fallback", "SQLite Fallback Row")
        db.append_message("s_fallback", role="user", content="Saved in SQLite")
    finally:
        db.close()

    monkeypatch.setattr(sessions_router, "_open_session_db_for_profile", lambda p, read_only=True: SessionDB(db_path=db_path, read_only=read_only))
    monkeypatch.setattr(sessions_router, "_session_db_path_for_profile", lambda p: db_path)
    monkeypatch.setattr(sessions_router, "_cron_default_profile", lambda: "default")
    monkeypatch.setattr(sessions_router, "_history_profile_home", lambda p: tmp_path)
    monkeypatch.setattr(sessions_router, "stamp_automated", lambda rows, home: rows)
    for ann in (
        "annotate_kanban_activity", "annotate_goal_activity", "annotate_cron_activity",
        "annotate_background_activity", "annotate_turn_activity", "annotate_subagent_activity",
        "annotate_review_wait",
    ):
        monkeypatch.setattr(sessions_router, ann, lambda rows, **kw: rows)

    res = sessions_router.get_sessions(limit=20, offset=0, archived="exclude", order="recent", profile=None)
    assert res["total"] == 1
    assert [s["id"] for s in res["sessions"]] == ["s_fallback"]

    # Also verify detail + messages fallback to SQLite on Aurora 503
    monkeypatch.setattr(sessions_router, "_serving_profile", lambda p: p or "default")
    det = sessions_router._session_detail_read("s_fallback", profile=None)
    assert det["id"] == "s_fallback"
    assert det["title"] == "SQLite Fallback Row"

    req = _make_request()
    msgs = asyncio.run(
        sessions_router.get_session_messages(
            req, "s_fallback", profile=None, limit=50, offset=0, order="latest",
            include_compacted=False, inline_images=True, after_id=None,
        )
    )
    assert msgs["session_id"] == "s_fallback"
    assert len(msgs["messages"]) == 1
    assert msgs["messages"][0]["content"] == "Saved in SQLite"


def test_web_router_search_from_aurora(fake_cp, monkeypatch):
    fake_cp.sessions["s_find_me"] = _sample_cp_session("s_find_me", title="Aurora Search Target")
    monkeypatch.setattr(sessions_router, "_serving_profile", lambda p: p or "default")
    res = asyncio.run(sessions_router.search_sessions(q="Search Target", limit=10, profile=None))
    assert len(res["results"]) == 1
    assert res["results"][0]["id"] == "s_find_me"


def test_canonical_runtime_mutations_write_through_to_aurora(fake_cp, tmp_path):
    """Desktop Archive / Sidebar / Rename / Delete go through hermes_state_runtime.mutate_runtime_session."""
    from hermes_state_runtime import begin_runtime_epoch, mutate_runtime_session

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        epoch = begin_runtime_epoch(db, instance_id="test-instance")
        db.create_session("s_mut_1", source="desktop", model="gpt-5", cwd="/tmp/work")
        assert fake_cp.sessions["s_mut_1"]["archived"] is False

        # Desktop Archive lands in mutate_runtime_session(..., operation='archive')
        res = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-test",
            session_id="s_mut_1",
            request_id="req-arch-1",
            operation="archive",
            payload={"archived": True},
            expected_revision=0,
        )
        assert res["archived"] is True
        assert fake_cp.sessions["s_mut_1"]["archived"] is True

        # Desktop Sidebar pin + unarchive + rename
        res2 = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-test",
            session_id="s_mut_1",
            request_id="req-pin-1",
            operation="sidebar",
            payload={"pinned": True, "archived": False, "title": "Renamed Via Mutation"},
            expected_revision=res["revision"],
        )
        assert res2["pinned"] is True
        assert res2["archived"] is False
        assert res2["title"] == "Renamed Via Mutation"
        assert fake_cp.sessions["s_mut_1"]["pinned"] is True
        assert fake_cp.sessions["s_mut_1"]["archived"] is False
        assert fake_cp.sessions["s_mut_1"]["title"] == "Renamed Via Mutation"
    finally:
        db.close()


def test_aurora_primary_full_lifecycle_creates_zero_sqlite_files(fake_cp, monkeypatch, tmp_path):
    """HERMES_AURORA_PRIMARY=1 runs create -> append -> mutate -> read -> search -> admit -> delete with ZERO SQLite."""
    from hermes_state_runtime import (
        RuntimeStoreError,
        admit_session_input,
        begin_runtime_epoch,
        list_session_admissions,
        mutate_runtime_session,
    )

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    never_db = tmp_path / "never_created_state.db"

    db = SessionDB(db_path=never_db)
    try:
        assert not never_db.exists()
        epoch = begin_runtime_epoch(db, instance_id="mbp-local-pg")
        assert epoch == 1

        # 1. Create session + append messages natively against Postgres
        db.create_session("s_prim_1", source="desktop", model="claude-opus-4-6", cwd="/Users/daveey/code")
        assert not never_db.exists()

        m1 = db.append_message("s_prim_1", role="user", content="Primary Postgres test", message_uid="pm-1")
        m2 = db.append_message("s_prim_1", role="assistant", content="Zero SQLite confirmed", message_uid="pm-2")
        assert m1 > 0 and m2 > m1

        # 2. Atomic fenced mutations (archive, sidebar rename+pin, conflict check, idempotent replay)
        r1 = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-local",
            session_id="s_prim_1",
            request_id="prim-arch-1",
            operation="archive",
            payload={"archived": True},
            expected_revision=0,
        )
        assert r1["archived"] is True
        assert r1["revision"] == 1

        # Wrong expected_revision raises typed RuntimeStoreError('revision_conflict')
        with pytest.raises(RuntimeStoreError) as exc_rev:
            mutate_runtime_session(
                db,
                epoch=epoch,
                principal_id="desktop-local",
                session_id="s_prim_1",
                request_id="prim-bad-rev",
                operation="rename",
                payload={"title": "Should Fail"},
                expected_revision=0,
            )
        assert exc_rev.value.reason == "revision_conflict"

        # Exact retry of prim-arch-1 replays idempotently
        r1_replay = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-local",
            session_id="s_prim_1",
            request_id="prim-arch-1",
            operation="archive",
            payload={"archived": True},
            expected_revision=0,
        )
        assert r1_replay == r1

        r2 = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-local",
            session_id="s_prim_1",
            request_id="prim-side-2",
            operation="sidebar",
            payload={"archived": False, "pinned": True, "title": "Postgres Primary Session"},
            expected_revision=1,
        )
        assert r2["revision"] == 2
        assert r2["pinned"] is True
        assert r2["title"] == "Postgres Primary Session"

        # 3. Read back session, messages, list, search, and admissions — still ZERO SQLite!
        sess = db.get_session("s_prim_1")
        assert sess is not None
        assert sess["title"] == "Postgres Primary Session"
        assert sess["pinned"] is True
        assert sess["runtime_revision"] == 2

        msgs = db.get_messages("s_prim_1", limit=10)
        assert [m["content"] for m in msgs] == ["Primary Postgres test", "Zero SQLite confirmed"]

        listed = db.list_sessions_rich(limit=10)
        assert [s["id"] for s in listed] == ["s_prim_1"]
        assert db.session_count() == 1

        found = aurora_sessions.search_sessions("Primary Session")
        assert [s["id"] for s in found] == ["s_prim_1"]

        adm = admit_session_input(
            db,
            epoch=epoch,
            principal_id="desktop-local",
            session_id="s_prim_1",
            request_id="adm-1",
            payload={"text": "Follow-up prompt"},
        )
        assert adm["status"] == "queued"
        assert len(list_session_admissions(db, session_id="s_prim_1", pending_only=True)) == 1

        # 4. Atomic fenced delete
        r_del = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-local",
            session_id="s_prim_1",
            request_id="prim-del-3",
            operation="delete",
            payload={},
            expected_revision=2,
            expected_generation=0,
        )
        assert r_del["deleted"] is True
        assert db.get_session("s_prim_1") is None

        # ZERO SQLite file created at any point!
        assert not never_db.exists()
        assert list(tmp_path.rglob("*.db*")) == []
    finally:
        db.close()


def test_aurora_primary_part_a_and_b_completeness_zero_sqlite(fake_cp, monkeypatch, tmp_path):
    """Verify usage, outcome, mute, gateway peer/routing, turn claim/settle/cancel/recover, stats, timeline, sidebar with ZERO SQLite."""
    from hermes_state_outcome import declare_outcome, get_outcome, set_muted
    from hermes_state_runtime import (
        admit_session_input,
        begin_runtime_epoch,
        cancel_session_input,
        claim_session_input,
        recover_session_inputs,
        settle_session_input,
    )

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    never_db = tmp_path / "never_part_ab.db"
    db = SessionDB(db_path=never_db)
    try:
        ep = begin_runtime_epoch(db, instance_id="mbp-part-ab")
        db.create_session("s_ab", source="telegram", model="claude-opus-4-6")
        db.append_message("s_ab", role="user", content="Check Part A & B", message_uid="ab-m1")

        # Usage accounting & totals
        db.update_token_counts("s_ab", input_tokens=500, output_tokens=150, estimated_cost_usd=0.04, absolute=True)
        db.queue_token_counts("s_ab", input_tokens=100, output_tokens=50, estimated_cost_usd=0.01)
        assert db.flush_token_counts() is True
        totals = db.usage_totals()
        assert totals["tokens"] == 800

        # Outcome & mute
        decl = declare_outcome("s_ab", {"kind": "done", "summary": "All green"}, db=db)
        assert decl["kind"] == "done"
        assert get_outcome("s_ab", db=db)["summary"] == "All green"
        muted_out = set_muted("s_ab", True, db=db)
        assert muted_out["kind"] == "muted"

        # Gateway peer & routing
        db.record_gateway_session_peer("s_ab", source="telegram", session_key="agent:main:tg:999", chat_id="999", chat_type="dm")
        peer = db.find_latest_gateway_session_for_peer(source="telegram", session_key="agent:main:tg:999")
        assert peer is not None and peer["id"] == "s_ab"
        db.save_gateway_routing_entry("agent:main:tg:999", '{"session_id":"s_ab"}', scope="default")
        assert db.load_gateway_routing_entries(scope="default") == {"agent:main:tg:999": '{"session_id":"s_ab"}'}

        # Turn claim -> settle & cancel -> crash recovery
        a1 = admit_session_input(db, epoch=ep, principal_id="tg", session_id="s_ab", request_id="r1", payload={"text": "hi"})
        a2 = admit_session_input(db, epoch=ep, principal_id="tg", session_id="s_ab", request_id="r2", payload={"text": "cancel me"})
        claimed = claim_session_input(db, epoch=ep, session_id="s_ab")
        assert claimed["admission_id"] == a1["admission_id"]
        assert claimed["status"] == "started"
        settled = settle_session_input(db, epoch=ep, admission_id=a1["admission_id"], generation=claimed["generation"], outcome="completed")
        assert settled["status"] == "terminal" and settled["outcome"] == "completed"
        cancelled = cancel_session_input(db, epoch=ep, admission_id=a2["admission_id"])
        assert cancelled["outcome"] == "cancelled"

        # Crash recovery on new epoch
        a3 = admit_session_input(db, epoch=ep, principal_id="tg", session_id="s_ab", request_id="r3", payload={"text": "in flight"})
        c3 = claim_session_input(db, epoch=ep, session_id="s_ab")
        assert c3["admission_id"] == a3["admission_id"]
        ep2 = begin_runtime_epoch(db, instance_id="mbp-part-ab-2")
        assert recover_session_inputs(db, epoch=ep2) == 1

        # Web router endpoints (stats, timeline, events, latest-descendant, outcome) with zero SQLite!
        monkeypatch.setattr(sessions_router, "_serving_profile", lambda p: p or "default")
        stats = asyncio.run(sessions_router.get_session_stats(profile=None))
        assert stats["total"] == 1
        tl = asyncio.run(sessions_router.get_session_timeline("s_ab", profile=None, limit=50, after_row_id=0))
        assert len(tl["entries"]) == 1
        evs = asyncio.run(sessions_router.get_session_events_route("s_ab", profile=None))
        assert evs["session_id"] == "s_ab"
        desc = asyncio.run(sessions_router.get_session_latest_descendant("s_ab", profile=None))
        assert desc["session_id"] == "s_ab"

        assert not never_db.exists()
        assert list(tmp_path.rglob("*.db*")) == []
    finally:
        db.close()


def test_aurora_primary_real_session_resume_and_prompt_helpers_zero_sqlite(
    fake_cp: _FakeControlPlane, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """End-to-end test invoking the REAL tui_gateway session.resume RPC handler + compression/conversation/lease
    SessionDB helpers under HERMES_AURORA_PRIMARY=1 with ZERO SQLite files created or opened."""
    from tui_gateway import methods_session, server as gw_server

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    repo_dir = tmp_path / "repo_alpha"
    repo_dir.mkdir()
    never_db = tmp_path / "state.db"

    db = SessionDB(db_path=never_db)
    # Verify diagnostic/health attributes exist on Aurora-primary SessionDB (prevents AttributeError regressions)
    assert db._db_corrupt is False
    assert db._wal_active is False
    assert db._conn is None

    try:
        # Build a 2-segment compression chain: s_root (ended by compression) -> s_tip (active)
        db.create_session("s_root", source="desktop", model="claude-opus-4-6", cwd=str(repo_dir))
        db.set_session_title("s_root", "Compression Lineage Chat")
        db.append_message("s_root", role="user", content="Earlier question before compaction", message_uid="m-root-1")
        db.append_message("s_root", role="assistant", content="Earlier answer before compaction", message_uid="m-root-2")
        db.end_session("s_root", end_reason="compression")

        db.create_session(
            "s_tip",
            source="desktop",
            model="claude-opus-4-6",
            cwd=str(repo_dir),
            parent_session_id="s_root",
        )
        db.set_session_title("s_tip", "Compression Lineage Chat")
        db.append_message("s_tip", role="user", content="Follow-up after compaction", message_uid="m-tip-1")
        db.append_message("s_tip", role="assistant", content="Latest reply after compaction", message_uid="m-tip-2")

        # Exercise SessionDB lineage, conversation, lease, model_config, and cwd helpers
        assert db.get_compression_chain("s_root") == ["s_root", "s_tip"]
        assert db.get_compression_tip("s_root") == "s_tip"
        assert db.get_compression_lineage("s_tip") == ["s_root", "s_tip"]
        assert db.get_conversation_root("s_tip") == "s_root"
        assert db.resolve_resume_session_id("s_root") == "s_tip"
        assert db.assert_resume_safe("s_tip") == 4
        assert db.assert_resume_safe("s_tip", tip_only=True) == 2

        model_hist, display_hist = db.get_resume_conversations("s_tip")
        assert len(model_hist) == 2
        assert len(display_hist) == 4
        conv = db.get_messages_as_conversation("s_tip", include_ancestors=True, include_row_ids=True)
        assert len(conv) == 4
        prefix = db.get_ancestor_display_prefix("s_tip")
        assert len(prefix) == 2
        assert db.latest_conversation_role("s_tip") == "assistant"
        tail = db.latest_conversation_tail("s_tip")
        assert tail is not None and tail["role"] == "assistant"
        assert db.get_latest_todo_result("s_tip") is None
        assert db.is_kanban_owned_session("s_tip") is False

        # Model config + turn lease lifecycle (used by prompt.submit / run_agent)
        db.seed_session_model_config("s_tip", {"reasoning_effort": "high"})
        db.patch_session_model_config("s_tip", {"custom_flag": True})
        assert db.get_session_model_config_value("s_tip", "reasoning_effort") == "high"
        assert db.get_session_model_config_value("s_tip", "custom_flag") is True

        holder = "test-worker:pid=1"
        assert db.try_acquire_session_turn_lease("s_tip", holder, ttl_seconds=60.0) is True
        assert db.session_turn_lease_owner("s_tip")["holder"] == holder
        assert db.refresh_session_turn_lease("s_tip", holder, ttl_seconds=90.0) is True
        assert db.session_turn_lease_expires_at("s_tip", holder) is not None
        assert db.request_turn_end("s_tip", holder, reason="user_stop") is True
        assert db.turn_end_requested("s_tip", holder) is True
        db.release_session_turn_lease("s_tip", holder)
        assert db.session_turn_lease_owner("s_tip") is None

        # Distinct cwds for projects.tree
        cwds = db.distinct_session_cwds()
        assert any(c["cwd"] == str(repo_dir) for c in cwds)

        # Now invoke the REAL tui_gateway "session.resume" RPC handler (cold + lazy + deferred)
        for mod in (methods_session, gw_server):
            monkeypatch.setattr(mod, "_profile_session_db", lambda _home: (db, False), raising=False)
            monkeypatch.setattr(mod, "_schedule_agent_build", lambda _sid: None, raising=False)
            monkeypatch.setattr(mod, "_schedule_session_cap_enforcement", lambda: None, raising=False)
            monkeypatch.setattr(mod, "_schedule_resume_hydration", lambda *a, **kw: None, raising=False)
            monkeypatch.setattr(mod, "_maybe_schedule_auto_continue", lambda *a, **kw: None, raising=False)
        resume_fn = gw_server._methods["session.resume"]

        # Cold resume targeting root id -> follows compression tip to s_tip and loads full 4-message display history!
        res_cold = resume_fn("rid-cold", {"session_id": "s_root"})
        assert "error" not in res_cold, res_cold
        result_cold = res_cold["result"]
        assert result_cold["resumed"] == "s_tip"
        assert result_cold["message_count"] == 4
        assert len(result_cold["messages"]) == 4

        # Clean up live session registry entry before testing lazy & deferred paths
        gw_server._sessions.pop(result_cold["session_id"], None)

        # Resume by exact title (exercises get_session_by_title -> _resume_follow_tip -> _resume_cold)
        res_by_title = resume_fn("rid-title", {"session_id": "Compression Lineage Chat"})
        assert "error" not in res_by_title, res_by_title
        assert res_by_title["result"]["resumed"] == "s_tip"
        gw_server._sessions.pop(res_by_title["result"]["session_id"], None)

        res_lazy = resume_fn("rid-lazy", {"session_id": "s_tip", "lazy": True})
        assert "error" not in res_lazy, res_lazy
        assert res_lazy["result"]["resumed"] == "s_tip"
        assert res_lazy["result"]["message_count"] == 2
        gw_server._sessions.pop(res_lazy["result"]["session_id"], None)

        res_def = resume_fn("rid-def", {"session_id": "s_tip", "defer_history": True})
        assert "error" not in res_def, res_def
        assert res_def["result"]["hydrating"] is True
        assert res_def["result"]["resumed"] == "s_tip"
        gw_server._sessions.pop(res_def["result"]["session_id"], None)

        assert not never_db.exists()
        assert list(tmp_path.rglob("state.db*")) == []
    finally:
        db.close()



def test_aurora_primary_real_profiles_projects_tree_zero_sqlite(
    fake_cp: _FakeControlPlane, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """End-to-end test invoking REAL get_profiles_projects_tree + project_tree_rows under
    HERMES_AURORA_PRIMARY=1 with profile homes containing ZERO state.db files on disk."""
    from tui_gateway import methods_projects

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    home_default = tmp_path / "home_default"
    home_default.mkdir()
    repo_a = tmp_path / "workspace_alpha"
    repo_a.mkdir()
    repo_b = tmp_path / "workspace_beta"
    repo_b.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home_default))

    # Populate two sessions in different workspaces via primary SessionDB (zero SQLite!)
    db = SessionDB(db_path=home_default / "state.db")
    try:
        db.create_session("s_proj_1", source="desktop", model="claude-opus-4-6", cwd=str(repo_a))
        db.set_session_title("s_proj_1", "Alpha Feature")
        db.append_message("s_proj_1", role="user", content="Build alpha", message_uid="p1-m1")

        db.create_session("s_proj_2", source="desktop", model="claude-opus-4-6", cwd=str(repo_b))
        db.set_session_title("s_proj_2", "Beta Fix")
        db.append_message("s_proj_2", role="user", content="Fix beta", message_uid="p2-m1")

        # Direct project_tree_rows call on primary SessionDB
        rows = methods_projects.project_tree_rows(db, 200)
        assert {r["id"] for r in rows} == {"s_proj_1", "s_proj_2"}
    finally:
        db.close()

    # Now invoke REAL get_profiles_projects_tree with NO state.db anywhere under tmp_path!
    monkeypatch.setattr(
        profiles_router,
        "_scoped_profile_targets",
        lambda _label, _profile=None: [("default", home_default)],
    )
    tree_resp = profiles_router.get_profiles_projects_tree(preview_limit=3, session_limit=200)
    assert tree_resp["errors"] == [], tree_resp
    assert set(tree_resp["scoped_session_ids"]) == {"s_proj_1", "s_proj_2"}, tree_resp
    assert len(tree_resp["projects"]) >= 1, tree_resp
    returned_sids = {
        s["id"]
        for proj in tree_resp["projects"]
        for s in (proj.get("previewSessions") or [])
    }
    assert {"s_proj_1", "s_proj_2"}.issubset(returned_sids)

    # Also exercise JSON-RPC projects.tree directly against primary SessionDB
    from tui_gateway import server as gw_server

    db2 = SessionDB(db_path=home_default / "state.db")
    try:
        monkeypatch.setattr(gw_server, "_get_db", lambda: db2, raising=False)
        rpc_tree = gw_server._methods["projects.tree"](
            "rid-tree", {"preview_limit": 3, "session_limit": 200, "include_discovered": False, "hydrate": False}
        )
        assert "error" not in rpc_tree, rpc_tree
        assert set(rpc_tree["result"]["scoped_session_ids"]) == {"s_proj_1", "s_proj_2"}
    finally:
        db2.close()

    assert not (home_default / "state.db").exists()
    assert list(tmp_path.rglob("state.db*")) == []


def test_aurora_primary_gateway_unattended_unknown_and_reap_notices_zero_sqlite(
    fake_cp: _FakeControlPlane, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Covers the two live blockers from hermes-gateway/backend under HERMES_AURORA_PRIMARY=1:
    1. gateway/session_unattended_unknown.py (settle_recovered_unattended) — previously crashed on db._read_pool
    2. tui_gateway/reap_notices.py (killed_subagents + retry_pending_killed_notices) — previously called db._read_all
    3. gateway/run_runtime.py / gateway/run_idle_exit.py / tui_gateway/notice_candidates.py / notice_guarantee.py
    4. aurora_sessions._aurora_cp_token() fallback-reads local ~/.hermes/aurora-cp.env on loopback URLs."""
    from gateway.session_unattended_unknown import settle_recovered_unattended
    from hermes_state_keys import CRON_PRINCIPAL_ID
    from hermes_state_runtime import (
        admit_session_input,
        begin_runtime_epoch,
        claim_session_input,
        list_session_admissions,
        recover_session_inputs,
    )
    from tui_gateway import notice_candidates, notice_guarantee, reap_notices

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    never_db = tmp_path / "state.db"

    # Verify _aurora_cp_token() fallback-reads local aurora-cp.env when env vars are unset
    monkeypatch.delenv("HERMES_AURORA_CP_TOKEN", raising=False)
    monkeypatch.delenv("HERMES_CP_API_TOKEN", raising=False)
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
    (tmp_path / "aurora-cp.env").write_text("HERMES_CP_API_TOKEN=test-loopback-secret\n", encoding="utf-8")
    aurora_sessions._ENV_TOKEN_CACHE = None
    assert aurora_sessions._aurora_cp_token() == "test-loopback-secret"

    db = SessionDB(db_path=never_db)
    # _read_pool, _read_budget, _read_permits MUST exist to prevent AttributeError
    assert hasattr(db, "_read_pool")
    assert hasattr(db, "_read_budget")
    assert hasattr(db, "_read_permits")

    try:
        # 1. Simulate crash recovery of an unattended cron admission + a human admission
        ep1 = begin_runtime_epoch(db, instance_id="gw-boot-1")
        db.create_session("s_cron_1", source="cron", model="claude-opus-4-6")
        db.create_session("s_human_1", source="desktop", model="claude-opus-4-6")

        cron_adm = admit_session_input(
            db, epoch=ep1, principal_id=CRON_PRINCIPAL_ID, session_id="s_cron_1",
            request_id="cron-req-1", payload={"text": "run nightly sweep"},
        )
        human_adm = admit_session_input(
            db, epoch=ep1, principal_id="user:daveey", session_id="s_human_1",
            request_id="human-req-1", payload={"text": "hello human"},
        )
        claim_session_input(db, epoch=ep1, session_id="s_cron_1")
        claim_session_input(db, epoch=ep1, session_id="s_human_1")

        # Boot on new epoch -> recover fences both 'unknown' -> settle_recovered_unattended settles ONLY cron!
        from gateway.session_local_recovery import release_handed_off_receipts

        ep2 = begin_runtime_epoch(db, instance_id="gw-boot-2")
        assert recover_session_inputs(db, epoch=ep2) == 2
        settled = settle_recovered_unattended(db, ep2)
        assert settled == 1
        release_handed_off_receipts(db, epoch=ep2)

        cron_rows = list_session_admissions(db, session_id="s_cron_1", pending_only=False)
        assert cron_rows[0]["admission_id"] == cron_adm["admission_id"]
        assert cron_rows[0]["status"] == "terminal"
        assert cron_rows[0]["outcome"] == "interrupted"

        human_rows = list_session_admissions(db, session_id="s_human_1", pending_only=False)
        assert human_rows[0]["admission_id"] == human_adm["admission_id"]
        assert human_rows[0]["status"] == "unknown"  # human admission stays paused for operator!

        # 2. tui_gateway/reap_notices.py (killed_subagents + retry_pending_killed_notices)
        db.create_session("s_parent", source="desktop", model="claude-opus-4-6")
        db.create_session("s_sub_killed", source="subagent", model="claude-opus-4-6", parent_session_id="s_parent")
        db.set_session_title("s_sub_killed", "Worker Subagent")
        db.append_message("s_sub_killed", role="user", content="Do work", message_uid="sub-m1")
        db.end_session("s_sub_killed", end_reason="startup_orphan_reap")

        killed = reap_notices.killed_subagents(db, ["s_sub_killed"])
        assert len(killed) == 1 and killed[0]["id"] == "s_sub_killed" and killed[0]["parent"] == "s_parent"

        # retry_pending_killed_notices delivers once, then idempotently sees it already delivered
        reap_notices._reset_for_tests()
        notified1 = reap_notices.retry_pending_killed_notices(db, now=time.time())
        assert notified1 == ["s_parent"]
        notified2 = reap_notices.retry_pending_killed_notices(db, now=time.time())
        assert notified2 == []

        # 3. Notice background sweep helpers never crash in primary mode
        assert notice_candidates.rows(db, "SELECT 1") == []
        assert notice_guarantee.candidates(db, now=time.time()) == []
        assert notice_guarantee.started_last_hour(db, "s_parent", now=time.time()) == 0

        # 4. Direct _read_ctx() / _read_all() / _read_one() defense-in-depth never open state.db
        with db._read_ctx() as conn:
            assert conn.execute("SELECT 1").fetchall() == []
        assert db._read_all("SELECT 1") == []
        assert db._read_one("SELECT 1") is None

        assert not never_db.exists()
        assert list(tmp_path.rglob("state.db*")) == []
    finally:
        db.close()



def test_aurora_primary_zero_direct_sqlite_opens_for_state_db(fake_cp, monkeypatch, tmp_path):
    """Aurora observers never open state.db; hosted-room coordination stays on disk."""
    import os
    import sqlite3
    from gateway import hosted_rooms
    from gateway.hosted_room_policy_checkpoint import HostedRoomPolicyCheckpoint
    from hermes_cli import (
        goal_session_activity,
        host_change_feed,
        kanban_annotation_lineage,
        kanban_annotation_local,
        kanban_origin_adapter,
        kanban_session_provenance,
        machine_throughput_metrics,
        profile_session_scan_cache,
        review_session_activity,
        session_list_flight,
        sqlite_safe_read,
        subagent_session_activity,
        turn_session_activity,
    )
    from hermes_session_state_events import StateWatcher
    from tui_gateway import automation_replay, kanban_replica_observer, session_notifications

    # Create real decoy SQLite files on disk BEFORE enabling primary mode (mimics hub where legacy files still exist).
    state_db = tmp_path / "state.db"
    shared_db = tmp_path / "shared-state.db"
    for p in (state_db, shared_db):
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE IF NOT EXISTS dummy (id INTEGER PRIMARY KEY)")
        c.commit()
        c.close()
    (tmp_path / "state.db-shm").write_bytes(b"\x00" * 96)

    fake_cp.sessions["s_parent"] = _sample_cp_session("s_parent", title="Parent Chat", source="desktop")
    fake_cp.sessions["s_child"] = {
        **_sample_cp_session("s_child", title="Subagent", source="subagent"),
        "parent_session_id": "s_parent",
        "ended_at": None,
        "started_at": time.time(),
    }

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")

    # Reset caches so every caller executes fresh under HERMES_AURORA_PRIMARY=1.
    goal_session_activity._reset_cache_for_tests()
    subagent_session_activity._reset_cache_for_tests()
    turn_session_activity._reset_cache_for_tests()
    review_session_activity._reset_cache_for_tests()
    machine_throughput_metrics.reset_cache()
    kanban_replica_observer.reset()

    forbidden_opens: list[tuple[str, str]] = []
    real_connect = sqlite3.connect
    real_open = os.open

    def _spy_connect(database, *args, **kwargs):
        s = str(database)
        if "mode=memory" not in s and "state.db" in s and "shared-state.db" not in s:
            forbidden_opens.append(("sqlite3.connect", s))
        return real_connect(database, *args, **kwargs)

    def _spy_open(path, *args, **kwargs):
        s = str(path)
        if "state.db" in s and "shared-state.db" not in s:
            forbidden_opens.append(("os.open", s))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _spy_connect)
    monkeypatch.setattr(os, "open", _spy_open)

    # 1. Observers & lock-safe readers
    assert kanban_replica_observer.fingerprint(state_db) is None
    assert host_change_feed.state_key(state_db) is host_change_feed.UNKNOWN
    assert session_list_flight.data_stamp(state_db) is None
    assert sqlite_safe_read.pread_lock_safe(tmp_path / "state.db-shm", 0, 96) is None

    # 2. Scan cache & StateWatcher
    cache = profile_session_scan_cache.ProfileSessionScanCache()
    assert cache.read(tmp_path, "k", lambda: ["ok"]) == ["ok"]
    assert cache._profiles == {}
    StateWatcher(store=None, path=state_db)()

    # 3. Session activity annotations & throughput metrics
    assert goal_session_activity.active_goal_sessions() == frozenset()
    rows = [{"id": "s_parent", "profile": "default"}]
    subagent_session_activity.annotate_subagent_activity(rows)
    assert turn_session_activity.live_turn_session_ids() == frozenset()
    review_session_activity.annotate_review_wait(rows)
    assert machine_throughput_metrics.counters(tmp_path) == {}
    assert machine_throughput_metrics.provider_counters(tmp_path) == {}

    # 4. Kanban annotation / lineage / origin / provenance
    assert "s_parent" in kanban_annotation_local.profile_sessions({"s_parent", "s_missing"})
    ids_key, _edges = kanban_annotation_lineage.key(state_db)
    assert "s_parent" in ids_key
    assert kanban_origin_adapter._resolve_session(state_db, "s_parent") == "s_parent"
    sources, readable = kanban_session_provenance._read_sources(str(state_db), ["s_parent"])
    assert readable is True and sources.get("s_parent") == "desktop"

    # 5. Notifications lineage & automation replay
    session_notifications._lineage_memo.clear()
    assert session_notifications._session_lineage("s_child") == ("s_parent",)
    assert automation_replay._has_journal(tmp_path) is False

    # 6. Hosted rooms (shared-state.db redirected to shared in-memory SQLite, ZERO disk opens!)
    hosted_rooms.prune_disbanded_rooms(shared_db)
    HostedRoomPolicyCheckpoint(shared_db)
    assert hosted_rooms.probe_hosted_room(shared_db, room_id="room-none") is False

    # 7. Background sweepers & Desktop change_watcher (zero state.db / shared-state.db handles!)
    from gateway import delivery_ledger
    from hermes_cli import kanban_awaiting
    from tools import async_delegation, async_delegation_idle
    from tui_gateway import change_watcher, kanban_unloaded_gates, producer_admission

    assert producer_admission.sweep_once() == []
    assert async_delegation_idle.ledger_quiet(state_db) is True
    conn_deleg = async_delegation.open_state_db(state_db, "state.db (test)")
    conn_deleg.close()
    assert (tmp_path / "async-delegations.db").exists()
    assert delivery_ledger._db_path().name == "delivery-ledger.db"
    assert kanban_awaiting.tui_chat_reachable("s_parent") is True
    assert kanban_unloaded_gates._session_empty("delegation").pending is False
    assert kanban_unloaded_gates._session_empty("reap").pending is False
    assert change_watcher._db_content_sig(shared_db, {}, lambda c, k: (None, False)) is None
    sig = change_watcher._session_db_content_sig(state_db)
    assert sig is not None and sig[0] == "aurora"
    assert change_watcher._moved_sessions(tmp_path, 0, 10) == []

    assert forbidden_opens == [], f"Unexpected disk opens under HERMES_AURORA_PRIMARY=1: {forbidden_opens}"


def test_aurora_primary_cold_session_sidebar_and_delete_mutations(fake_cp, monkeypatch, tmp_path):
    """Under HERMES_AURORA_PRIMARY=1, cold sessions (legacy timestamp IDs, local-* IDs, and
    messaging rows) can be archived, renamed, pinned, and deleted without cold-mounting SQLite
    state_meta receipts, while ownership/profile/missing checks still fail closed."""
    import asyncio
    from types import SimpleNamespace

    from gateway.session_authority import SessionAuthority
    from gateway.session_contract import SessionActor, SessionRef
    from gateway.session_mutations import mutate_session
    from hermes_state import SessionDB
    from hermes_state_runtime import RuntimeStoreError, begin_runtime_epoch

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")

    fake_cp.sessions["20261128_030825_227faf"] = {
        **_sample_cp_session("20261128_030825_227faf", title="Investigate token usage", source="desktop"),
        "metadata": {
            "user_id": "uid:1000",
            "chat_id": "20261128_030825_227faf",
            "session_key": "agent:main:local:dm:20261128_030825_227faf",
            # Backfilled legacy SQLite counters inside metadata must NOT shadow top-level 0!
            "runtime_revision": 6,
            "runtime_generation": "7",
        },
        "runtime_revision": 0,
        "runtime_generation": 0,
    }
    fake_cp.sessions["local-abc123"] = {
        **_sample_cp_session("local-abc123", title="Coglet Orchestrator", source="cli"),
        "metadata": {
            "user_id": "uid:1000",
            "chat_id": "local-abc123",
            "session_key": "agent:main:local:dm:local-abc123",
        },
        "runtime_revision": 2,
        "runtime_generation": 1,
    }
    fake_cp.sessions["xdm_1"] = {
        **_sample_cp_session("xdm_1", title="X DM", source="x-dm"),
        "metadata": {
            "user_id": "@regardthefrost",
            "chat_id": "xdm_1",
            "session_key": "agent:main:x-dm:dm:xdm_1",
        },
        "runtime_revision": 1,
        "runtime_generation": 0,
    }
    fake_cp.sessions["foreign_local"] = {
        **_sample_cp_session("foreign_local", title="Other user chat", source="desktop"),
        "metadata": {
            "user_id": "uid:9999",
            "chat_id": "foreign_local",
            "session_key": "agent:main:local:dm:foreign_local",
        },
        "runtime_revision": 0,
        "runtime_generation": 0,
    }

    db = SessionDB(tmp_path / "state.db")
    try:
        epoch = begin_runtime_epoch(db, instance_id="inst-cold-archive")
        runner = SimpleNamespace(_draining=False, session_store=None)
        authority = SessionAuthority(
            runner, profile_id=str(tmp_path), instance_id="inst-cold-archive", db=db, epoch=epoch
        )
        actor = SessionActor(
            subject="uid:1000",
            profile_id=str(tmp_path),
            transport_id="t1",
            capabilities=frozenset({"session:read", "session:control"}),
        )

        # 1. Cold legacy timestamp-ID desktop session: top-level 0 must not fall back to
        # metadata's stale counters (6/'7'), and archive succeeds (previously 404 not_found).
        snap_legacy = db.get_session("20261128_030825_227faf")
        assert snap_legacy is not None
        assert snap_legacy["runtime_revision"] == 0
        assert snap_legacy["runtime_generation"] == 0
        res_legacy = asyncio.run(
            mutate_session(
                authority,
                actor,
                SessionRef(str(tmp_path), "20261128_030825_227faf"),
                {
                    "session_id": "20261128_030825_227faf",
                    "request_id": "req-archive-legacy",
                    "expected_revision": snap_legacy["runtime_revision"],
                    "expected_generation": snap_legacy["runtime_generation"],
                    "operation": "sidebar",
                    "payload": {"archived": True, "pinned": False},
                },
            )
        )
        assert res_legacy["archived"] is True
        assert fake_cp.sessions["20261128_030825_227faf"]["archived"] is True

        # 2. Cold local-* session: sidebar patch succeeds (previously 503 storage_unavailable).
        res_local = asyncio.run(
            mutate_session(
                authority,
                actor,
                SessionRef(str(tmp_path), "local-abc123"),
                {
                    "session_id": "local-abc123",
                    "request_id": "req-unread-local",
                    "expected_revision": 2,
                    "expected_generation": 1,
                    "operation": "sidebar",
                    "payload": {"unread": False},
                },
            )
        )
        assert res_local["unread"] is False

        # 3. Cold messaging chat with remote peer user_id: archive succeeds.
        res_msg = asyncio.run(
            mutate_session(
                authority,
                actor,
                SessionRef(str(tmp_path), "xdm_1"),
                {
                    "session_id": "xdm_1",
                    "request_id": "req-archive-xdm",
                    "expected_revision": 1,
                    "expected_generation": 0,
                    "operation": "sidebar",
                    "payload": {"archived": True},
                },
            )
        )
        assert res_msg["archived"] is True
        assert fake_cp.sessions["xdm_1"]["archived"] is True

        # 4. Foreign-owned cold local session is still refused with permission_denied.
        with pytest.raises(RuntimeStoreError) as exc_perm:
            asyncio.run(
                mutate_session(
                    authority,
                    actor,
                    SessionRef(str(tmp_path), "foreign_local"),
                    {
                        "session_id": "foreign_local",
                        "request_id": "req-foreign",
                        "expected_revision": 0,
                        "expected_generation": 0,
                        "operation": "sidebar",
                        "payload": {"archived": True},
                    },
                )
            )
        assert exc_perm.value.reason == "permission_denied"

        # 5. Missing session still raises not_found.
        with pytest.raises(RuntimeStoreError) as exc_missing:
            asyncio.run(
                mutate_session(
                    authority,
                    actor,
                    SessionRef(str(tmp_path), "does-not-exist"),
                    {
                        "session_id": "does-not-exist",
                        "request_id": "req-missing",
                        "expected_revision": 0,
                        "expected_generation": 0,
                        "operation": "sidebar",
                        "payload": {"archived": True},
                    },
                )
            )
        assert exc_missing.value.reason == "not_found"

        # 6. Cold delete succeeds and replays idempotently after the row is gone.
        delete_params = {
            "session_id": "local-abc123",
            "request_id": "req-delete-local",
            "expected_revision": 3,
            "expected_generation": 1,
            "operation": "delete",
            "payload": {},
        }
        res_del = asyncio.run(
            mutate_session(authority, actor, SessionRef(str(tmp_path), "local-abc123"), delete_params)
        )
        assert res_del["deleted"] is True
        assert "local-abc123" not in fake_cp.sessions
        res_del_replay = asyncio.run(
            mutate_session(authority, actor, SessionRef(str(tmp_path), "local-abc123"), delete_params)
        )
        assert res_del_replay == res_del

        assert list(tmp_path.rglob("state.db*")) == []
    finally:
        db.close()


def test_aurora_list_sessions_forwards_child_flags_and_projects_internal_child(monkeypatch, tmp_path):
    captured_params: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/sessions":
            captured_params.append(dict(request.url.params))
            return httpx.Response(
                200,
                json={
                    "sessions": [
                        {
                            "id": "s_root",
                            "source": "desktop",
                            "profile_name": "default",
                            "title": "Root",
                            "metadata": {},
                        },
                        {
                            "id": "s_sub",
                            "source": "desktop",
                            "profile_name": "default",
                            "parent_session_id": "s_root",
                            "title": "Subagent: Legacy",
                            "metadata": {"_delegate_from": "s_root"},
                        },
                        {
                            "id": "s_branch",
                            "source": "desktop",
                            "profile_name": "default",
                            "parent_session_id": "s_root",
                            "title": "Branch",
                            "metadata": {"_branched_from": "s_root"},
                        },
                    ],
                    "total": 3,
                    "profile_totals": {"default": 3},
                    "limit": 20,
                    "offset": 0,
                },
            )
        if request.method == "PUT" and request.url.path.startswith("/v1/sessions/"):
            captured_params.append(json.loads(request.content.decode("utf-8")))
            sid = request.url.path.removesuffix("/ensure").rsplit("/", 1)[-1]
            return httpx.Response(200, json={"session": {"id": sid}})
        return httpx.Response(404)

    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    client = httpx.Client(base_url="http://fake-cp", transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(aurora_sessions, "_get_client", lambda: client)

    res = aurora_sessions.list_sessions(profile_name="default", limit=20)
    assert captured_params[-1]["include_children"] == "false"
    assert captured_params[-1]["include_subagents"] == "false"
    by_id = {r["id"]: r for r in res["sessions"]}
    assert by_id["s_root"]["is_internal_child"] is False
    assert by_id["s_sub"]["is_internal_child"] is True
    assert by_id["s_branch"]["is_internal_child"] is False
    assert by_id["s_branch"]["_branched_from"] == "s_root"

    aurora_sessions.list_sessions(profile_name="default", parent_session_id="s_root")
    assert captured_params[-1]["include_children"] == "true"

    aurora_sessions.list_sessions(profile_name="default", include_children=False, include_subagents=True)
    assert captured_params[-1]["include_children"] == "false"
    assert captured_params[-1]["include_subagents"] == "true"

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session(
            "s_new_sub",
            source="subagent",
            parent_session_id="s_root",
            model_config={"_delegate_from": "s_root", "model": "test"},
        )
        put_body = captured_params[-1]
        assert put_body["metadata"]["_delegate_from"] == "s_root"
    finally:
        db.close()
        client.close()







def test_aurora_primary_admission_lookup_and_finish_result(fake_cp, monkeypatch, tmp_path):
    """GET /v1/admissions/{id} powers get_session_admission, find_session_admission, finish_result, and admission_result."""
    from gateway.session_results import admission_result, finish_result
    from hermes_state_runtime import (
        admit_session_input,
        begin_runtime_epoch,
        claim_session_input,
        find_session_admission,
        get_session_admission,
    )

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("s_adm_1", source="cron")
        epoch = begin_runtime_epoch(db, instance_id="inst-cron")
        admitted = admit_session_input(
            db,
            epoch=epoch,
            principal_id="cron:job-1",
            session_id="s_adm_1",
            request_id="req-cron-1",
            intent="queue",
            payload={"text": "run nightly check"},
        )
        adm_id = admitted["admission_id"]

        fetched = get_session_admission(db, admission_id=adm_id)
        assert fetched is not None
        assert fetched["admission_id"] == adm_id
        assert fetched["target_session_id"] == "s_adm_1"
        assert get_session_admission(db, admission_id="adm_missing") is None

        found = find_session_admission(db, principal_id="cron:job-1", session_id="s_adm_1", request_id="req-cron-1")
        assert found is not None
        assert found["admission_id"] == adm_id

        claimed = claim_session_input(db, epoch=epoch, session_id="s_adm_1")
        assert isinstance(claimed, dict)
        settled, reply = finish_result(
            db,
            epoch=epoch,
            row=claimed,
            response="nightly ok",
            outcome="completed",
            result={"result": {"final_response": "nightly ok", "messages": [], "completed": True}, "usage": {}},
        )
        assert settled["status"] == "terminal"
        assert reply == "nightly ok"

        loaded = admission_result(db, adm_id)
        assert loaded is not None
        assert loaded["result"]["final_response"] == "nightly ok"

        # Retry after terminal must return the saved result without re-settling
        settled2, reply2 = finish_result(
            db,
            epoch=epoch,
            row=claimed,
            response="should not overwrite",
            outcome="failed",
        )
        assert settled2["status"] == "terminal"
        assert reply2 == "nightly ok"
    finally:
        db.close()


def test_aurora_primary_settlement_restart_durability_and_stale_cas(fake_cp, monkeypatch, tmp_path):
    """Committed results survive SessionDB restart and refused stale CAS never overwrites them."""
    from gateway.session_results import admission_result, finish_result
    from hermes_state_runtime import RuntimeStoreError, admit_session_input, begin_runtime_epoch, claim_session_input, settle_session_input

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    db1 = SessionDB(db_path=tmp_path / "state.db")
    try:
        db1.create_session("s_dur_1", source="cron")
        epoch = begin_runtime_epoch(db1, instance_id="inst-dur")
        admitted = admit_session_input(db1, epoch=epoch, principal_id="cron:job-1", session_id="s_dur_1", request_id="req-dur-1", intent="queue", payload={"text": "hello"})
        claimed = claim_session_input(db1, epoch=epoch, session_id="s_dur_1")
        assert isinstance(claimed, dict)
        settled, reply = finish_result(
            db1, epoch=epoch, row=claimed, response="GOOD", outcome="completed",
            result={"result": {"final_response": "GOOD", "messages": [], "completed": True}, "usage": {}},
        )
        assert settled["status"] == "terminal" and reply == "GOOD"
        with pytest.raises(RuntimeStoreError) as exc_info:
            settle_session_input(
                db1, epoch=epoch, admission_id=admitted["admission_id"], generation=claimed["generation"] + 99,
                outcome="failed", result={"result": {"final_response": "BAD", "messages": []}, "usage": {}},
            )
        assert exc_info.value.reason == "stale_generation"
    finally:
        db1.close()

    # Reopen fresh SessionDB (empty in-memory _aurora_meta): Postgres result_json is durable
    db2 = SessionDB(db_path=tmp_path / "state.db")
    try:
        loaded = admission_result(db2, admitted["admission_id"])
        assert loaded is not None and loaded["result"]["final_response"] == "GOOD"
        settled_retry, reply_retry = finish_result(db2, epoch=epoch, row=claimed, response="STALE RETRY", outcome="failed")
        assert settled_retry["status"] == "terminal" and reply_retry == "GOOD"
    finally:
        db2.close()


def test_aurora_primary_resolve_unknown_and_steer_fencing(fake_cp, monkeypatch, tmp_path):
    """resolve_unknown persists _captured + profile_name; steer fences on generation and replays cleanly."""
    from gateway.session_results import admission_result
    from hermes_state_runtime import (
        RuntimeStoreError, admit_session_input, begin_runtime_epoch, claim_session_input,
        recover_session_inputs, resolve_unknown_session_input, steer_session_input,
    )

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("s_fence_1", source="desktop")
        ep1 = begin_runtime_epoch(db, instance_id="inst-1")
        a1 = admit_session_input(db, epoch=ep1, principal_id="u1", session_id="s_fence_1", request_id="req-1", intent="queue", payload={"text": "first"})
        c1 = claim_session_input(db, epoch=ep1, session_id="s_fence_1")
        assert isinstance(c1, dict)
        a2 = admit_session_input(db, epoch=ep1, principal_id="u1", session_id="s_fence_1", request_id="req-2", intent="queue", payload={"text": "steer me"})

        with pytest.raises(RuntimeStoreError) as bad_gen:
            steer_session_input(db, epoch=ep1, admission_id=a2["admission_id"], generation=c1["generation"] + 5)
        assert bad_gen.value.reason == "session_idle"
        with pytest.raises(RuntimeStoreError) as bad_type:
            steer_session_input(db, epoch=ep1, admission_id=a2["admission_id"], generation=True)  # type: ignore[arg-type]
        assert bad_type.value.reason == "session_idle"
        with pytest.raises(RuntimeStoreError) as already_started:
            steer_session_input(db, epoch=ep1, admission_id=a1["admission_id"], generation=c1["generation"])
        assert already_started.value.reason == "admission_started"

        steered, committed = steer_session_input(db, epoch=ep1, admission_id=a2["admission_id"], generation=c1["generation"])
        assert committed is True and steered["outcome"] == "steering"
        steered_again, committed_again = steer_session_input(db, epoch=ep1, admission_id=a2["admission_id"], generation=c1["generation"])
        assert committed_again is False and steered_again["admission_id"] == a2["admission_id"]

        ep2 = begin_runtime_epoch(db, instance_id="inst-2")
        assert recover_session_inputs(db, epoch=ep2) == 1
        captured_payload = {"result": {"final_response": "CAPTURED ANSWER", "messages": [], "completed": True}, "usage": {}}
        # A captured answer commits only for a row stamped by this same owner epoch (expected_owner_epoch):
        # the new epoch cannot commit epoch 1's lost turn as its own answer.
        with pytest.raises(RuntimeStoreError) as foreign_capture:
            resolve_unknown_session_input(db, epoch=ep2, admission_id=a1["admission_id"], generation=c1["generation"], _captured=("completed", captured_payload))
        assert foreign_capture.value.reason == "stale_generation"
        assert fake_cp.admissions[a1["admission_id"]]["status"] == "unknown"
        # The owner whose settlement write failed (its own unknown row) does commit the captured answer.
        fake_cp.admissions[a1["admission_id"]]["owner_epoch"] = ep2
        resolved = resolve_unknown_session_input(db, epoch=ep2, admission_id=a1["admission_id"], generation=c1["generation"], _captured=("completed", captured_payload))
        assert resolved["status"] == "terminal" and resolved["outcome"] == "completed"
        patch_reqs = [b for m, p, b in fake_cp.requests if m == "PATCH" and p == f"/v1/admissions/{a1['admission_id']}"]
        assert patch_reqs and patch_reqs[-1].get("profile_name") == "default"
    finally:
        db.close()

    db_reopened = SessionDB(db_path=tmp_path / "state.db")
    try:
        loaded = admission_result(db_reopened, a1["admission_id"])
        assert loaded is not None and loaded["result"]["final_response"] == "CAPTURED ANSWER"
    finally:
        db_reopened.close()


def test_aurora_primary_steer_revert_and_transfer_settlement(fake_cp, monkeypatch, tmp_path):
    """revert_steer_input requeues undelivered steers; settle_session_input settles _transfers atomically."""
    from hermes_state_runtime import (
        admit_session_input,
        begin_runtime_epoch,
        claim_session_input,
        get_session_admission,
        revert_steer_input,
        settle_session_input,
        steer_session_input,
    )

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("s_steer_life", source="desktop")
        epoch = begin_runtime_epoch(db, instance_id="inst-steer")
        a1 = admit_session_input(db, epoch=epoch, principal_id="u1", session_id="s_steer_life", request_id="r1", intent="queue", payload={"text": "base"})
        c1 = claim_session_input(db, epoch=epoch, session_id="s_steer_life")
        assert isinstance(c1, dict)
        gen = c1["generation"]

        # 1. Steer a2 then revert_steer_input -> returns True and requeues a2; second revert returns False
        a2 = admit_session_input(db, epoch=epoch, principal_id="u1", session_id="s_steer_life", request_id="r2", intent="queue", payload={"text": "revert me"})
        _, committed = steer_session_input(db, epoch=epoch, admission_id=a2["admission_id"], generation=gen)
        assert committed is True
        assert revert_steer_input(db, epoch=epoch, admission_id=a2["admission_id"], generation=gen) is True
        a2_after = get_session_admission(db, admission_id=a2["admission_id"])
        assert a2_after is not None and (a2_after["status"], a2_after["outcome"]) == ("queued", None)
        assert revert_steer_input(db, epoch=epoch, admission_id=a2["admission_id"], generation=gen) is False

        # 2. Steer a3 (undelivered) and a4 (delivered), settle a1 with _transfers={a3: False, a4: True}
        a3 = admit_session_input(db, epoch=epoch, principal_id="u1", session_id="s_steer_life", request_id="r3", intent="queue", payload={"text": "undelivered"})
        a4 = admit_session_input(db, epoch=epoch, principal_id="u1", session_id="s_steer_life", request_id="r4", intent="queue", payload={"text": "delivered"})
        assert steer_session_input(db, epoch=epoch, admission_id=a3["admission_id"], generation=gen)[1] is True
        assert steer_session_input(db, epoch=epoch, admission_id=a4["admission_id"], generation=gen)[1] is True

        settled = settle_session_input(
            db,
            epoch=epoch,
            admission_id=a1["admission_id"],
            generation=gen,
            outcome="completed",
            _transfers={a3["admission_id"]: False, a4["admission_id"]: True},
        )
        assert settled["status"] == "terminal" and settled["outcome"] == "completed"
        a3_after = get_session_admission(db, admission_id=a3["admission_id"])
        a4_after = get_session_admission(db, admission_id=a4["admission_id"])
        assert a3_after is not None and (a3_after["status"], a3_after["outcome"]) == ("queued", None)
        assert a4_after is not None and (a4_after["status"], a4_after["outcome"]) == ("terminal", "steered")
        # Once settled steered, revert_steer_input returns False
        assert revert_steer_input(db, epoch=epoch, admission_id=a4["admission_id"], generation=gen) is False
    finally:
        db.close()


def test_get_sessions_batch_dedupes_chunks_filters_and_includes_lineage(fake_cp):
    assert aurora_sessions.get_sessions_batch([]) == {}
    assert fake_cp.requests == []

    fake_cp.sessions["s_a"] = _sample_cp_session("s_a", profile_name="default", title="Alpha")
    fake_cp.sessions["s_b"] = _sample_cp_session("s_b", profile_name="worker", title="Beta")
    fake_cp.sessions["s_b"]["lineage_id"] = "s_root"
    fake_cp.sessions["s_root"] = _sample_cp_session("s_root", profile_name="worker", title="Root")

    got = aurora_sessions.get_sessions_batch(["s_a", "s_missing", "s_b", "s_a", ""])
    assert set(got.keys()) == {"s_a", "s_b"}
    assert got["s_a"]["title"] == "Alpha"
    assert got["s_b"]["title"] == "Beta"
    batch_reqs = [r for r in fake_cp.requests if r[:2] == ("POST", "/v1/sessions/batch")]
    assert len(batch_reqs) == 1
    assert batch_reqs[0][2] == {"session_ids": ["s_a", "s_missing", "s_b"]}

    # Profile filtering + include_lineage
    got_worker = aurora_sessions.get_sessions_batch(
        ["s_a", "s_b"], profile_name="worker", include_lineage=True
    )
    assert list(got_worker.keys()) == ["s_b"]
    assert set(got_worker["s_b"]["_lineage_ids"]) == {"s_root", "s_b"}

    # Auto-chunking when len(ids) > 500
    fake_cp.requests.clear()
    many_ids = [f"s_chunk_{i}" for i in range(505)]
    fake_cp.sessions["s_chunk_0"] = _sample_cp_session("s_chunk_0", title="First")
    fake_cp.sessions["s_chunk_504"] = _sample_cp_session("s_chunk_504", title="Last")
    got_many = aurora_sessions.get_sessions_batch(many_ids)
    assert set(got_many.keys()) == {"s_chunk_0", "s_chunk_504"}
    chunk_reqs = [r for r in fake_cp.requests if r[:2] == ("POST", "/v1/sessions/batch")]
    assert [len(r[2]["session_ids"]) for r in chunk_reqs] == [500, 5]


@pytest.mark.parametrize("status_code", [404, 405])
def test_get_sessions_batch_falls_back_cleanly_on_404_or_405(fake_cp, status_code):
    fake_cp.batch_status_override = status_code
    fake_cp.sessions["s1"] = _sample_cp_session("s1", profile_name="default", title="One")
    fake_cp.sessions["s2"] = _sample_cp_session("s2", profile_name="default", title="Two")

    got = aurora_sessions.get_sessions_batch(["s1", "missing", "s2", "s1"], profile_name="default")
    assert set(got.keys()) == {"s1", "s2"}
    assert got["s1"]["title"] == "One"
    assert got["s2"]["title"] == "Two"
    assert [r[:2] for r in fake_cp.requests] == [
        ("POST", "/v1/sessions/batch"),
        ("GET", "/v1/sessions/s1"),
        ("GET", "/v1/sessions/missing"),
        ("GET", "/v1/sessions/s2"),
    ]


def test_get_sessions_batch_raises_on_control_plane_failure(fake_cp):
    fake_cp.fail_reads = True
    with pytest.raises(aurora_sessions.AuroraSessionsError):
        aurora_sessions.get_sessions_batch(["s1", "s2"])


def test_pytest_guard_blocks_live_aurora_sessions_and_prod_token(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Inside pytest, SessionDB and aurora_sessions must refuse live CP calls and ~/.hermes/aurora-cp.env reads."""
    from pathlib import Path as _Path

    aurora_sessions.set_http_client_for_tests(None)
    aurora_sessions.close_client()
    aurora_sessions._ENV_TOKEN_CACHE = None
    try:
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/hermes_cli/test_aurora_sessions.py::test_pytest_guard")
        monkeypatch.delenv("HERMES_AURORA_ALLOW_IN_PYTEST", raising=False)
        monkeypatch.delenv("HERMES_AURORA_CP_TOKEN", raising=False)
        monkeypatch.delenv("HERMES_CP_API_TOKEN", raising=False)
        monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")

        # Never fall back to ~/.hermes/aurora-cp.env when HERMES_HOME is unset, "~/.hermes", or ~/.hermes
        monkeypatch.delenv("HERMES_HOME", raising=False)
        assert aurora_sessions._read_local_cp_env_token() == ""
        monkeypatch.setenv("HERMES_HOME", "~/.hermes")
        assert aurora_sessions._read_local_cp_env_token() == ""
        monkeypatch.setenv("HERMES_HOME", str(_Path.home() / ".hermes"))
        assert aurora_sessions._read_local_cp_env_token() == ""

        # Symlink aliasing a protected default root's aurora-cp.env must also be blocked
        fake_home = tmp_path / "fake_home"
        fake_default = fake_home / ".hermes"
        fake_default.mkdir(parents=True)
        (fake_default / "aurora-cp.env").write_text("HERMES_CP_API_TOKEN=prod-secret\n", encoding="utf-8")
        alias_home = tmp_path / "alias_home"
        alias_home.mkdir()
        (alias_home / "aurora-cp.env").symlink_to(fake_default / "aurora-cp.env")
        monkeypatch.setattr(_Path, "home", classmethod(lambda cls: fake_home))
        monkeypatch.setenv("HERMES_HOME", str(alias_home))
        aurora_sessions._ENV_TOKEN_CACHE = None
        assert aurora_sessions._read_local_cp_env_token() == ""

        # Explicit isolated temp HERMES_HOME with its own aurora-cp.env IS allowed
        iso_home = tmp_path / "isolated_home"
        iso_home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(iso_home))
        aurora_sessions._ENV_TOKEN_CACHE = None
        assert aurora_sessions._read_local_cp_env_token() == ""
        (iso_home / "aurora-cp.env").write_text("HERMES_CP_API_TOKEN=isolated-test-token\n", encoding="utf-8")
        aurora_sessions._ENV_TOKEN_CACHE = None
        assert aurora_sessions._read_local_cp_env_token() == "isolated-test-token"

        # Refuse live CP URLs (prod port 8780, portless loopback, non-loopback, malformed)
        monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
        monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
        for bad_url in (
            "http://127.0.0.1:8780",
            "http://localhost",
            "http://[::1]:8780",
            "http://100.104.201.88:8780",
            "http://127.0.0.1:notaport",
            "http://127.0.0.1:99999",
        ):
            assert aurora_sessions._is_live_control_plane_url(bad_url) is True
            monkeypatch.setenv("HERMES_AURORA_CP_URL", bad_url)
            with pytest.raises(aurora_sessions.AuroraSessionsError, match="Refusing live Aurora Control Plane call"):
                aurora_sessions._get_client()

        # Exact regression: SessionDB(db_path=tmp_path/'state.db') with leaked HERMES_AURORA_PRIMARY=1
        # must fail loudly before touching live Aurora, never writing 'chat-controls' into production.
        monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
        db = SessionDB(db_path=tmp_path / "state.db")
        try:
            with pytest.raises(aurora_sessions.AuroraSessionsError, match="Refusing live Aurora Control Plane call"):
                db.create_session("chat-controls", source="desktop")
        finally:
            db.close()

        # Ephemeral loopback test servers are allowed
        assert aurora_sessions._is_live_control_plane_url("http://127.0.0.1:18780") is False
        assert aurora_sessions._is_live_control_plane_url("http://[::1]:18780") is False
        monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:18780")
        client = aurora_sessions._get_client()
        assert str(client.base_url).rstrip("/") == "http://127.0.0.1:18780"
        aurora_sessions.close_client()

        # Opt-in escape hatch disables the guard, and unsetting it refuses even a previously cached _SHARED_CLIENT
        assert aurora_sessions._pytest_live_aurora_blocked({"PYTEST_CURRENT_TEST": "x"}) is True
        assert aurora_sessions._pytest_live_aurora_blocked({}) is False
        monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
        monkeypatch.setenv("HERMES_AURORA_ALLOW_IN_PYTEST", "1")
        assert aurora_sessions._pytest_live_aurora_blocked() is False
        cached = aurora_sessions._get_client()
        assert str(cached.base_url).rstrip("/") == "http://127.0.0.1:8780"
        monkeypatch.delenv("HERMES_AURORA_ALLOW_IN_PYTEST", raising=False)
        with pytest.raises(aurora_sessions.AuroraSessionsError, match="Refusing live Aurora Control Plane call"):
            aurora_sessions._get_client()
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        aurora_sessions.close_client()
        aurora_sessions._ENV_TOKEN_CACHE = None


def test_aurora_turn_lease_syncs_active_turn_state_and_routing_snapshot(fake_cp, monkeypatch, tmp_path):
    """Turn lease acquire/renew/release, turn-1 insert, compression rotation, and end_session sync active_turn_state."""
    import os
    from hermes_state_routing_snapshot import active_routing_entries

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        # 1. Existing session: acquire -> running, renew -> running, release -> idle.
        db.create_session("s_live_turn", source="desktop")
        assert fake_cp.sessions["s_live_turn"]["active_turn_state"] == "idle"

        holder = f"turn-test:pid={os.getpid()}"
        assert db.try_acquire_session_turn_lease("s_live_turn", holder, ttl_seconds=60.0) is True
        assert fake_cp.sessions["s_live_turn"]["active_turn_state"] == "running"

        assert db.refresh_session_turn_lease("s_live_turn", holder, ttl_seconds=90.0) is True
        assert fake_cp.sessions["s_live_turn"]["active_turn_state"] == "running"

        # Spawned subagent and tool children must NOT borrow parent's active_turn_state or clobber parent lease target.
        db.create_session("s_sub_child", source="subagent", parent_session_id="s_live_turn")
        assert fake_cp.sessions["s_sub_child"]["active_turn_state"] == "idle"
        db.create_session("s_tool_child", source="tool", parent_session_id="s_live_turn")
        assert fake_cp.sessions["s_tool_child"]["active_turn_state"] == "idle"

        # Compression continuation child DOES inherit running state while parent turn lease is held.
        db.create_session("s_live_turn_tip", source="desktop", parent_session_id="s_live_turn")
        assert fake_cp.sessions["s_live_turn_tip"]["active_turn_state"] == "running"

        # Ending old compressed segment clears its active_turn_state to idle.
        db.end_session("s_live_turn", "compression")
        assert fake_cp.sessions["s_live_turn"]["active_turn_state"] == "idle"

        # Renewing with the pre-compression admission id keeps tip running without re-marking ended parent running.
        assert db.refresh_session_turn_lease("s_live_turn", holder, ttl_seconds=90.0) is True
        assert fake_cp.sessions["s_live_turn"]["active_turn_state"] == "idle"
        assert fake_cp.sessions["s_live_turn_tip"]["active_turn_state"] == "running"

        # Wrong-holder release must NOT clobber the active turn state.
        db.release_session_turn_lease("s_live_turn", "foreign-holder:pid=999999")
        assert fake_cp.sessions["s_live_turn_tip"]["active_turn_state"] == "running"

        # Releasing the lease using the original admission session_id clears the rotated tip too.
        db.release_session_turn_lease("s_live_turn", holder)
        assert fake_cp.sessions["s_live_turn"]["active_turn_state"] == "idle"
        assert fake_cp.sessions["s_live_turn_tip"]["active_turn_state"] == "idle"

        # Transient error in get_compression_tip during release must never raise and still clear session_id.
        assert db.try_acquire_session_turn_lease("s_live_turn_tip", holder, ttl_seconds=60.0) is True
        assert fake_cp.sessions["s_live_turn_tip"]["active_turn_state"] == "running"
        monkeypatch.setattr(db, "get_compression_tip", lambda _sid: (_ for _ in ()).throw(RuntimeError("boom")))
        db.release_session_turn_lease("s_live_turn_tip", holder)
        assert fake_cp.sessions["s_live_turn_tip"]["active_turn_state"] == "idle"

        # 2. Turn-1 session: lease acquired BEFORE row exists -> row inserted with active_turn_state='running'.
        assert db.try_acquire_session_turn_lease("s_turn1", holder, ttl_seconds=60.0) is True
        db.create_session("s_turn1", source="desktop")
        assert fake_cp.sessions["s_turn1"]["active_turn_state"] == "running"
        db.release_session_turn_lease("s_turn1", holder)
        assert fake_cp.sessions["s_turn1"]["active_turn_state"] == "idle"

        # 3. active_routing_entries returns () cleanly on Aurora instead of crashing on _AURORA_NULL_CONN.
        assert active_routing_entries(db, "s_turn1") == ()
    finally:
        db.close()


def test_refresh_session_outcome_forwards_explicit_process_fields(monkeypatch):
    import httpx
    import json

    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/s-proc/refresh-outcome"
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"session_id": "s-proc", "changed": True, "outcome": {"kind": "waiting"}})

    aurora_sessions.set_http_client_for_tests(
        httpx.Client(base_url="http://cp.test", transport=httpx.MockTransport(handler))
    )
    try:
        res = aurora_sessions.refresh_session_outcome(
            "s-proc",
            trigger="notice",
            profile_name="work",
            processes=[{"id": "process:p1", "state": "running", "pid": 12, "birth": 34}],
            process_source="hub:home1",
            processes_error="process_read_failed:OSError",
            live_process_ids=["p1"],
        )
    finally:
        aurora_sessions.set_http_client_for_tests(None)

    assert res == {"session_id": "s-proc", "changed": True, "outcome": {"kind": "waiting"}}
    assert sent == [
        {
            "trigger": "notice",
            "profile_name": "work",
            "processes": [{"id": "process:p1", "state": "running", "pid": 12, "birth": 34}],
            "process_source": "hub:home1",
            "processes_error": "process_read_failed:OSError",
            "live_process_ids": ["p1"],
        }
    ]
