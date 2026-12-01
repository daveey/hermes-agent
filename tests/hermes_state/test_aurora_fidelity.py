"""Aurora must preserve state, or refuse unsupported mutations explicitly."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import httpx
import pytest

from hermes_cli import aurora_sessions
from hermes_state import SessionDB
from tests.hermes_cli.test_aurora_sessions import fake_cp


@pytest.fixture(name="primary")
def _primary_fixture(request, monkeypatch, tmp_path):
    cp = request.getfixturevalue("fake_cp")
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db = SessionDB(tmp_path / "state.db")
    db.create_session("fidelity", "telegram", session_key="chat:key", chat_id="42", user_id="u")
    yield db, cp
    db.close()


def test_shared_state_persists_across_processes(monkeypatch, tmp_path):
    from hermes_cli.sqlite_util import open_db
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    path = tmp_path / "shared-state.db"
    conn = open_db(path, db_label="shared test")
    conn.execute("CREATE TABLE coordination(value TEXT)")
    conn.execute("INSERT INTO coordination VALUES ('durable')")
    conn.commit()
    conn.close()
    assert path.is_file()
    code = "from hermes_cli.sqlite_util import open_db; import sys; c=open_db(sys.argv[1],db_label='child'); print(c.execute('SELECT value FROM coordination').fetchone()[0]); c.close()"
    child = subprocess.run([sys.executable, "-c", code, str(path)], env=os.environ.copy(), capture_output=True, text=True, check=True)
    assert child.stdout.strip() == "durable"


@pytest.mark.parametrize("method", ["_write_sql", "_write_rowcount"])
def test_unsupported_sql_write_refuses_instead_of_succeeding(primary, method):
    db, _ = primary
    with pytest.raises(NotImplementedError, match="UPDATE unsupported"):
        getattr(db, method)("UPDATE unsupported")


def test_unsupported_sql_read_answers_empty_and_logs(primary, caplog):
    import hermes_state
    db, _ = primary
    hermes_state._AURORA_UNPORTED_READS.discard("SELECT unsupported")
    with caplog.at_level("WARNING"):
        assert db._read_one("SELECT unsupported") is None
        assert db._read_all("SELECT unsupported") == []
    assert sum("un-ported SQL read" in r.getMessage() for r in caplog.records) == 1


def test_main_callers_of_unported_reads_keep_working(primary, caplog):
    """resolve_session_by_title / subagent_session_ids answered on main; they must not raise here."""
    db, _ = primary
    db.create_session("titled", "cli")
    db.set_session_title("titled", "my project")
    assert db.resolve_session_by_title("my project") == "titled"
    assert db.subagent_session_ids("sub-1", "_subagent_id") == []


def test_prompt_refresh_epoch_uses_host_local_meta(primary, caplog):
    db, _ = primary
    with caplog.at_level("WARNING"):
        assert db.prompt_refresh_epoch("fidelity") == 0
        assert db.request_prompt_refresh("fidelity") == 1
        assert db.request_prompt_refresh() == 2
        assert db.prompt_refresh_epoch("fidelity") == 2
        assert db.prompt_refresh_epoch("other") == 2
    assert not [r for r in caplog.records if "prompt_refresh" in r.getMessage()]


def test_handoff_watcher_queue_under_aurora(primary):
    db, _ = primary
    assert not db.has_pending_handoffs() and db.list_pending_handoffs() == []
    assert db.request_handoff("fidelity", "telegram")
    assert db.has_pending_handoffs()
    assert [r["id"] for r in db.list_pending_handoffs()] == ["fidelity"]
    assert db.claim_handoff("fidelity") and not db.claim_handoff("fidelity")
    assert not db.has_pending_handoffs()
    db.complete_handoff("fidelity")
    assert db.get_handoff_state("fidelity")["state"] == "completed"


def test_session_lock_is_not_the_host_wide_coordination_lock(primary):
    """db._lock is held across control-plane HTTP calls; it must not stall other instances' lease ops."""
    import threading
    db, _ = primary
    other = SessionDB(db.db_path)
    try:
        assert db._lock is not db._aurora_coord
        result = {}
        with db._lock:
            worker = threading.Thread(target=lambda: result.setdefault(
                "ok", other.try_acquire_session_turn_lease("fidelity", "holder-two")))
            worker.start()
            worker.join(5)
        assert result.get("ok") is True
    finally:
        other.close()


def test_search_matches_content_without_downloading_transcripts(primary, monkeypatch):
    db, _ = primary
    db.create_session("needle-session", "cli")
    db.append_message("needle-session", "user", "the hidden haystack word")
    for i in range(5):
        db.create_session(f"plain-{i}", "cli")
        db.append_message(f"plain-{i}", "user", "nothing here")
    monkeypatch.setattr(type(db), "get_messages", lambda *a, **k: pytest.fail("per-session transcript download"))
    rows = db.list_sessions_rich(search_query="haystack", limit=50)
    assert [r["id"] for r in rows] == ["needle-session"]
    assert {r["id"] for r in db.list_sessions_rich(search_query="plain-", limit=50)} == {f"plain-{i}" for i in range(5)}


@pytest.mark.parametrize("method,args", [
    ("replace_messages", ("fidelity", [{"role": "user", "content": "replacement"}])),
    ("clear_messages", ("fidelity",)),
    ("deactivate_message", ("fidelity", 1)),
    ("set_user_message_content", ("fidelity", 1, "changed")),
    ("set_message_reaction", ("fidelity", 1, "👍")),
])
def test_unsupported_message_mutations_refuse(primary, method, args):
    db, _ = primary
    with pytest.raises(NotImplementedError, match=method):
        getattr(db, method)(*args)


def test_find_origin_and_expiry(primary):
    db, _ = primary
    assert db.find_session_by_origin(platform="TELEGRAM", chat_id="42", user_id="u") == "fidelity"
    db.set_expiry_finalized("fidelity")
    assert db.get_session("fidelity")["expiry_finalized"] == 1


@pytest.mark.parametrize("batch", [False, True])
def test_message_field_roundtrip(primary, batch):
    db, _ = primary
    fields = {
        "reasoning_details": [{"type": "reasoning", "text": "detail"}],
        "codex_reasoning_items": [{"id": "r", "type": "reasoning"}],
        "codex_message_items": [{"id": "m", "type": "message"}],
        "api_content": "api replay", "effect_disposition": "observed",
    }
    identities = {"tool_call_uids": {"call": "stable-call"}, "absorbed_message_uids": ["absorbed"]}
    if batch:
        db.append_messages_batch("fidelity", [{"role": "assistant", "content": "answer", **fields, **identities}])
    else:
        db.append_message("fidelity", "assistant", "answer", **fields)
    got = db.get_messages("fidelity")[0]
    for key, value in (fields | (identities if batch else {})).items():
        actual = got[key]
        if isinstance(actual, str) and isinstance(value, (list, dict)):
            actual = json.loads(actual)
        assert actual == value


@pytest.mark.parametrize("latest", [False, True])
def test_unbounded_messages_and_platform_id(primary, latest):
    db, _ = primary
    db.append_messages_batch("fidelity", [{"role": "user", "content": str(i), "platform_message_id": str(i)} for i in range(1101)])
    rows = db.get_messages("fidelity", latest=latest)
    assert [m["content"] for m in rows] == [str(i) for i in range(1101)]
    # Match main: dedupe is a bounded recent-message probe, not a transcript scan.
    assert not db.has_platform_message_id("fidelity", "0")
    assert db.has_platform_message_id("fidelity", "1100")


def test_session_create_fields(primary):
    db, _ = primary
    db.create_session("fields", "telegram", system_prompt="prompt", origin_json='{"chat_id":"42"}', transport_profile="gateway", model_config={"provider": "test"})
    row = db.get_session("fields")
    assert row["system_prompt"] == "prompt"
    assert row["origin_json"] == '{"chat_id":"42"}'
    assert row["transport_profile"] == "gateway"
    config = row["model_config"]
    assert (json.loads(config) if isinstance(config, str) else config) == {"provider": "test"}


def test_ensure_existing_session_keeps_stored_fields(primary):
    db, _ = primary
    db.create_session("keep", "telegram", system_prompt="prompt", origin_json='{"chat_id":"42"}',
                      transport_profile="gateway", model_config={"provider": "test"})
    db.ensure_session("keep", "telegram")
    db.create_session("keep", "telegram")
    row = db.get_session("keep")
    assert row["system_prompt"] == "prompt"
    assert row["origin_json"] == '{"chat_id":"42"}'
    assert row["transport_profile"] == "gateway"
    config = row["model_config"]
    assert (json.loads(config) if isinstance(config, str) else config) == {"provider": "test"}


def test_production_delete_shape_deletes(primary):
    """TUI / CLI / web callers pass exclude_active_write_guards (and web adds include_compression_chain)."""
    db, _ = primary
    db.create_session("other", "telegram")
    assert db.delete_session("fidelity", exclude_active_write_guards=True)
    assert db.get_session("fidelity") is None
    assert db.delete_sessions(["other", "missing"], exclude_active_write_guards=True,
                              include_compression_chain=True) == 1
    assert db.get_session("other") is None


def test_delete_honours_host_local_write_guards(primary):
    from hermes_state_errors import SessionActiveWriteGuardError
    db, _ = primary
    db.create_session("locked", "telegram")
    assert db.try_acquire_session_turn_lease("fidelity", "holder-one")
    with pytest.raises(SessionActiveWriteGuardError):
        db.delete_session("fidelity", exclude_active_write_guards=True)
    assert db.try_acquire_compression_lock("locked", "holder-two")
    skipped: list[str] = []
    assert db.delete_sessions(["fidelity", "locked"], exclude_active_write_guards=True, skipped_ids=skipped) == 0
    assert skipped == ["fidelity", "locked"]
    assert db.get_session("fidelity") is not None and db.get_session("locked") is not None
    db.release_session_turn_lease("fidelity", "holder-one")
    assert db.delete_session("fidelity", exclude_active_write_guards=True)


def test_delete_compression_chain(primary):
    db, _ = primary
    db.end_session("fidelity", "compression")
    db.create_session("tip", "telegram", parent_session_id="fidelity")
    db.create_session("branch", "telegram", parent_session_id="fidelity", model_config={"_branched_from": "fidelity"})
    assert db.delete_session("tip", exclude_active_write_guards=True, include_compression_chain=True)
    assert db.get_session("tip") is None and db.get_session("fidelity") is None
    assert db.get_session("branch") is not None


def test_end_first_wins(primary):
    db, _ = primary
    db.end_session("fidelity", "compression")
    first = db.get_session("fidelity")
    db.end_session("fidelity", "shutdown")
    second = db.get_session("fidelity")
    assert second["end_reason"] == "compression"
    assert second["ended_at"] == first["ended_at"]


def test_git_generation_fence(primary):
    db, _ = primary
    old = db.update_session_cwd("fidelity", "/old")
    new = db.update_session_cwd("fidelity", "/new")
    assert new > old
    assert not db.publish_session_git_metadata("fidelity", "/old", old, git_branch="stale")
    assert db.publish_session_git_metadata("fidelity", "/new", new, git_branch="fresh")
    assert db.get_session("fidelity")["git_branch"] == "fresh"


@pytest.mark.parametrize("filters", [{"session_key": "wrong"}, {"search_query": "not-present"}, {"workspace_key": "/elsewhere"}, {"id_query": "no-such-id"}])
def test_list_filters(primary, filters):
    db, _ = primary
    assert db.list_sessions_rich(**filters) == []


def test_delete_guards(primary):
    db, _ = primary
    assert not db.delete_session("fidelity", expected_delete_ids=["different"])
    assert db.get_session("fidelity") is not None
    assert not db.delete_session("fidelity", expected_display_messages={"fidelity": [{"content": "drift"}]})
    assert db.get_session("fidelity") is not None


def test_delete_missing_returns_false(primary, monkeypatch):
    db, _ = primary
    client = httpx.Client(base_url="http://cp", transport=httpx.MockTransport(lambda request: httpx.Response(404, json={"detail": "not found"})))
    monkeypatch.setattr(aurora_sessions, "_get_client", lambda: client)
    try:
        assert not db.delete_session("missing")
        assert db.delete_sessions(["missing"]) == 0
    finally:
        client.close()


def test_meta_and_turn_leases_shared_by_instances(primary):
    db, _ = primary
    db.set_meta("persistent", "value")
    other = SessionDB(db.db_path)
    try:
        assert other.get_meta("persistent") == "value"
        assert db.try_acquire_session_turn_lease("fidelity", "holder-one")
        assert not other.try_acquire_session_turn_lease("fidelity", "holder-two")
        assert other.request_turn_end("fidelity", "holder-one", reason="stop")
        assert db.turn_end_requested("fidelity", "holder-one")
        db.release_session_turn_lease("fidelity", "holder-one")
        assert other.try_acquire_session_turn_lease("fidelity", "holder-two")
    finally:
        other.close()


@pytest.mark.parametrize("resolve", [False, True])
def test_admission_result_preserved(primary, resolve):
    from hermes_state_runtime import settle_session_input, resolve_unknown_session_input
    from hermes_state_terminal import RESULT_PREFIX
    db, cp = primary
    cp.admissions["adm"] = {"admission_id": "adm", "status": "unknown" if resolve else "started", "generation": 1, "owner_epoch": 1}
    result = {"final_response": "captured answer"}
    if resolve:
        resolve_unknown_session_input(db, epoch=1, admission_id="adm", generation=1, _captured=("completed", result))
    else:
        settle_session_input(db, epoch=1, admission_id="adm", generation=1, outcome="completed", result=result)
    assert db.get_meta(RESULT_PREFIX + "adm") is not None
    assert cp.admissions["adm"]["result"] is not None


@pytest.mark.parametrize("resolve", [False, True])
def test_terminal_write_callback_does_not_block_transition(primary, resolve):
    """Gateway owners always pass a SQLite transcript closer; under Aurora the admission must still
    settle/resolve (a refusal would leave the row unknown and pause the FIFO)."""
    from hermes_state_runtime import resolve_unknown_session_input, settle_session_input
    db, cp = primary
    cp.admissions["adm"] = {"admission_id": "adm", "status": "unknown" if resolve else "started",
                            "generation": 1, "owner_epoch": 1}
    calls = []
    callback = lambda conn, row: calls.append(row)
    if resolve:
        row = resolve_unknown_session_input(db, epoch=1, admission_id="adm", generation=1, _terminal_write=callback)
        assert row["outcome"] == "interrupted"
    else:
        settle_session_input(db, epoch=1, admission_id="adm", generation=1, outcome="completed",
                             _terminal_write=callback)
    assert cp.admissions["adm"]["status"] == "terminal"
    assert calls == []


def test_settle_steer_transfers_commit_atomically_in_control_plane(primary):
    """Steer transfers ride the same fenced PATCH (main's control-plane transfers), never dropped."""
    from hermes_state_runtime import settle_session_input
    db, cp = primary
    cp.admissions["adm"] = {"admission_id": "adm", "status": "started", "generation": 1, "owner_epoch": 1}
    cp.admissions["steer"] = {"admission_id": "steer", "status": "terminal", "outcome": "steering",
                              "generation": 1, "owner_epoch": 1}
    settled = settle_session_input(db, epoch=1, admission_id="adm", generation=1, outcome="completed",
                                   _transfers={"steer": True})
    assert settled["status"] == "terminal"
    assert cp.admissions["steer"]["outcome"] == "steered"
    body = [b for m, p, b in cp.requests if m == "PATCH" and p == "/v1/admissions/adm"][-1]
    assert body["transfers"] == {"steer": True} and body["expected_owner_epoch"] == 1


def test_settle_stale_owner_epoch_refused(primary):
    from hermes_state_runtime import RuntimeStoreError, settle_session_input
    db, cp = primary
    cp.admissions["adm"] = {"admission_id": "adm", "status": "started", "generation": 1, "owner_epoch": 2}
    with pytest.raises(RuntimeStoreError, match="stale_generation"):
        settle_session_input(db, epoch=1, admission_id="adm", generation=1, outcome="completed")
    assert cp.admissions["adm"]["status"] == "started"


def test_meta_survives_subprocess(primary):
    db, _ = primary
    db.set_meta("subprocess-key", "durable")
    code = "from hermes_state import SessionDB; import sys; d=SessionDB(sys.argv[1]); print(d.get_meta('subprocess-key')); d.set_meta('from-child','saved'); d.close()"
    child = subprocess.run([sys.executable, "-c", code, str(db.db_path)], env=os.environ.copy(), capture_output=True, text=True, check=True)
    assert child.stdout.strip() == "durable"
    assert db.get_meta("from-child") == "saved"


def test_filtered_session_paging(primary):
    db, _ = primary
    for i in range(505):
        db.create_session(f"page-{i}", "telegram", session_key="match" if i % 2 else "other", cwd="/repo/sub", git_repo_root="/repo")
    matching = db.list_sessions_rich(session_key="match", workspace_key="/repo", limit=2, offset=249)
    assert len(matching) == 2
    assert all(r["session_key"] == "match" for r in matching)
    assert len(db.list_sessions_rich(session_key="match", limit=1000)) == 252


def test_hot_turn_state_and_compression_fields(primary):
    import time
    db, _ = primary
    assert db.get_compression_lineage("fidelity") == ["fidelity"]
    assert db.get_compression_failure_cooldown_row("fidelity")["session_exists"]
    db.record_compression_failure_cooldown("fidelity", time.time() + 1000, "failed")
    assert db.get_compression_failure_cooldown("fidelity")["error"] == "failed"
    db.clear_compression_failure_cooldown("fidelity")
    assert db.get_compression_failure_cooldown("fidelity") is None
    db.set_compression_fallback_streak("fidelity", 3)
    assert db.get_compression_fallback_streak("fidelity") == 3
    db.clear_session_activity_labels("fidelity")
    assert db.get_session("fidelity")["last_activity_description"] is None


def test_after_id_unbounded(primary):
    db, _ = primary
    db.append_messages_batch("fidelity", [{"role": "user", "content": str(i)} for i in range(1101)])
    messages = db.get_messages("fidelity", after_id=1)
    assert len(messages) == 1100
    assert messages[0]["content"] == "1"
    assert messages[-1]["content"] == "1100"


def test_captured_result_stale_owner_refused(primary):
    from hermes_state_runtime import resolve_unknown_session_input, RuntimeStoreError
    db, cp = primary
    cp.admissions["adm"] = {"admission_id": "adm", "status": "unknown", "generation": 1, "owner_epoch": 2}
    with pytest.raises(RuntimeStoreError, match="stale_generation"):
        resolve_unknown_session_input(db, epoch=1, admission_id="adm", generation=1,
                                      _captured=("completed", {"final_response": "wrong owner"}))
    assert cp.admissions["adm"]["status"] == "unknown"


def test_live_identity_keys_and_generated_tool_identity(primary):
    db, _ = primary
    call = {"id": "call-1", "type": "function", "function": {"name": "probe", "arguments": "{}"}}
    db.append_messages_batch("fidelity", [
        {"role": "assistant", "content": None, "tool_calls": [call],
         "_tool_call_uids": {"call-1": "stable-call"}, "_absorbed_message_uids": ["absorbed"]},
        {"role": "tool", "content": "result", "tool_call_id": "call-1"},
    ])
    rows = db.get_messages("fidelity")
    assert rows[0]["tool_call_uids"] == {"call-1": "stable-call"}
    assert rows[0]["absorbed_message_uids"] == ["absorbed"]
    assert rows[1]["tool_call_uid"] == "stable-call"
    db.append_message("fidelity", "assistant", tool_calls=[call])
    assert db.get_messages("fidelity")[-1]["tool_call_uids"]["call-1"]


# Frozen historical PUT payload shape from _insert_session_row at
# 13eba311a5cc840c99efc325b4153abc5e054ff6: model_config was omitted,
# while _session_insert_metadata flattened its lineage markers. Keep this
# independent of git object availability so shallow CI always exercises it.
_HISTORICAL_FORK_PAYLOAD = {
    "source": "telegram", "profile_name": "default",
    "parent_session_id": "fidelity", "started_at": 1796025600.0,
    "last_activity_at": 1796025600.0,
}


@pytest.mark.parametrize("marker", ["_branched_from", "_reset_from"])
def test_delete_compression_chain_keeps_flattened_historical_fork(primary, marker):
    db, cp = primary
    db.end_session("fidelity", "compression")
    db.create_session("tip", "telegram", parent_session_id="fidelity")
    aurora_sessions.primary_upsert_session(
        "historical-fork", **_HISTORICAL_FORK_PAYLOAD, metadata={marker: "fidelity"})
    assert "model_config" not in cp.sessions["historical-fork"]["metadata"]
    assert db.get_session("historical-fork")[marker] == "fidelity"
    assert db.delete_session("tip", exclude_active_write_guards=True, include_compression_chain=True)
    assert db.get_session("tip") is None and db.get_session("fidelity") is None
    assert db.get_session("historical-fork") is not None


def test_delete_compression_chain_keeps_flattened_delegate_child(primary):
    db, cp = primary
    db.end_session("fidelity", "compression")
    db.create_session("tip", "telegram", parent_session_id="fidelity")
    aurora_sessions.primary_upsert_session("flat-delegate", source="telegram", parent_session_id="fidelity",
                                           profile_name=db._aurora_profile_name(),
                                           metadata={"_delegate_from": "fidelity"})
    assert "model_config" not in cp.sessions["flat-delegate"]["metadata"]
    assert db.delete_session("tip", exclude_active_write_guards=True, include_compression_chain=True)
    assert db.get_session("flat-delegate") is not None


def test_create_does_not_replace_stable_creation_fields(primary):
    db, cp = primary
    db.create_session("stable", "telegram", system_prompt="original prompt", origin_json='{"chat_id":"original"}',
                      transport_profile="original", model_config={"provider": "original"})
    before = json.loads(json.dumps(cp.sessions["stable"]["metadata"]))
    db.ensure_session("stable", "telegram", system_prompt="replacement prompt",
                      origin_json='{"chat_id":"replacement"}', transport_profile="replacement",
                      model_config={"provider": "replacement", "_branched_from": "x"})
    db.create_session("stable", "telegram", origin_json='{"chat_id":"replacement"}', transport_profile="replacement")
    assert cp.sessions["stable"]["metadata"] == before
    row = db.get_session("stable")
    assert (row["system_prompt"], row["origin_json"], row["transport_profile"]) == (
        "original prompt", '{"chat_id":"original"}', "original")
    assert row["_branched_from"] is None


def test_create_fills_only_unset_creation_fields(primary):
    db, cp = primary
    db.create_session("partial", "telegram", transport_profile="original")
    db.create_session("partial", "telegram", transport_profile="replacement", origin_json='{"chat_id":"first"}')
    meta = cp.sessions["partial"]["metadata"]
    assert (meta["transport_profile"], meta["origin_json"]) == ("original", '{"chat_id":"first"}')
    db.create_session("partial", "telegram", origin_json='{"chat_id":"second"}')
    assert cp.sessions["partial"]["metadata"]["origin_json"] == '{"chat_id":"first"}'


@pytest.mark.parametrize("operation", ["create_session", "ensure_session"])
def test_creation_uses_one_ensure_put_without_reads_or_host_lock(primary, monkeypatch, operation):
    db, cp = primary
    cp.requests.clear()
    held = []

    def handler(request):
        held.append(getattr(db._aurora_coord.local, "depth", 0))
        return cp.handler(request)

    with httpx.Client(base_url="http://cp", transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(aurora_sessions, "_get_client", lambda: client)
        getattr(db, operation)("unlocked", "telegram", system_prompt="prompt",
                              origin_json="origin", transport_profile="gateway",
                              model_config={"provider": "original", "_branched_from": "parent"})
    assert held == [0]
    assert [(m, p) for m, p, _ in cp.requests] == [("PUT", "/v1/sessions/unlocked/ensure")]
    assert cp.requests[0][2]["metadata"] == {
        "system_prompt": "prompt", "origin_json": "origin", "transport_profile": "gateway",
        "model_config": {"provider": "original", "_branched_from": "parent"}, "_branched_from": "parent",
    }


@pytest.mark.parametrize("response", [
    httpx.Response(404, json={"detail": "old server"}),
    httpx.Response(503, json={"detail": "unavailable"}),
    httpx.Response(200, content=b"not json"),
    *[httpx.Response(200, json=body) for body in (
        [], {}, {"session": None}, {"session": []}, {"session": {}}, {"session": {"id": "wrong"}},
    )],
])
@pytest.mark.parametrize("operation", ["create_session", "ensure_session"])
def test_creation_ensure_fails_closed_without_fallback(primary, monkeypatch, response, operation):
    db, cp = primary
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        return response

    with httpx.Client(base_url="http://cp", transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(aurora_sessions, "_get_client", lambda: client)
        with pytest.raises((aurora_sessions.AuroraSessionsError, aurora_sessions.AuroraRuntimeRefusal)):
            getattr(db, operation)("refused", "telegram", system_prompt="prompt")
    assert requests == [("PUT", "/v1/sessions/refused/ensure")]
    assert "refused" not in cp.sessions


@pytest.mark.parametrize("marker", ["_delegate_from", "_branched_from", "_reset_from"])
def test_ensure_preserves_historical_flattened_markers_when_filling_config(primary, marker):
    db, cp = primary
    aurora_sessions.primary_upsert_session(
        "historical", **_HISTORICAL_FORK_PAYLOAD, metadata={marker: "fidelity", "model_config": None})
    db.ensure_session("historical", "telegram", model_config={"provider": "new", marker: "wrong"})
    meta = cp.sessions["historical"]["metadata"]
    assert meta[marker] == "fidelity"
    assert meta["model_config"]["provider"] == "new"


def test_ensure_treats_empty_creation_values_as_already_set(primary):
    db, cp = primary
    db.create_session("empty", "telegram", system_prompt="", origin_json="", transport_profile="", model_config={})
    before = dict(cp.sessions["empty"]["metadata"])
    db.ensure_session("empty", "telegram", system_prompt="new", origin_json="new", transport_profile="new",
                      model_config={"_delegate_from": "wrong", "_branched_from": "wrong", "_reset_from": "wrong"})
    assert cp.sessions["empty"]["metadata"] == before
    assert {k: before[k] for k in ("system_prompt", "origin_json", "transport_profile", "model_config")} == {
        "system_prompt": "", "origin_json": "", "transport_profile": "", "model_config": {},
    }


@pytest.mark.parametrize("existing", [{}, {
    "system_prompt": None, "origin_json": None, "transport_profile": None, "model_config": None,
}])
def test_ensure_fills_missing_or_null_creation_fields(primary, existing):
    db, cp = primary
    aurora_sessions.primary_upsert_session("unset", metadata=existing)
    db.ensure_session("unset", "telegram", system_prompt="prompt", origin_json="origin",
                      transport_profile="gateway", model_config={"provider": "first"})
    meta = cp.sessions["unset"]["metadata"]
    assert {k: meta[k] for k in ("system_prompt", "origin_json", "transport_profile", "model_config")} == {
        "system_prompt": "prompt", "origin_json": "origin", "transport_profile": "gateway",
        "model_config": {"provider": "first"},
    }


def test_ordinary_upsert_still_replaces_metadata(primary):
    db, cp = primary
    db.create_session("ordinary", "telegram", system_prompt="original")
    cp.requests.clear()
    aurora_sessions.primary_upsert_session("ordinary", metadata={"system_prompt": "replacement"})
    assert [(m, p) for m, p, _ in cp.requests] == [("PUT", "/v1/sessions/ordinary")]
    assert cp.sessions["ordinary"]["metadata"]["system_prompt"] == "replacement"


# Fake-CP ensure precedence checks. These pin the client contract double to the
# deployed CP rules; they are NOT evidence of PostgreSQL atomicity (CP tests own that).
_LINEAGE_MARKERS = ("_delegate_from", "_branched_from", "_reset_from")


def _flat_markers(meta):
    return {k: meta[k] for k in _LINEAGE_MARKERS if meta.get(k) is not None}


@pytest.mark.parametrize("marker", _LINEAGE_MARKERS)
def test_ensure_historical_flat_marker_overrides_conflicting_nested_marker(primary, marker):
    db, cp = primary
    aurora_sessions.primary_upsert_session(
        "conflict", **_HISTORICAL_FORK_PAYLOAD, metadata={marker: "historical", "model_config": None})
    db.ensure_session("conflict", "telegram",
                      model_config={"provider": "new", **{k: "incoming" for k in _LINEAGE_MARKERS}})
    meta = cp.sessions["conflict"]["metadata"]
    assert _flat_markers(meta) == {marker: "historical"}
    assert meta["model_config"] == {"provider": "new", marker: "historical"}


def test_ensure_historical_reset_enriches_config_and_drops_incoming_delegate(primary):
    db, cp = primary
    aurora_sessions.primary_upsert_session(
        "reset-enrich", **_HISTORICAL_FORK_PAYLOAD, metadata={"_reset_from": "old-reset"})
    db.ensure_session("reset-enrich", "telegram",
                      model_config={"provider": "new", "_delegate_from": "wrong-delegate"})
    meta = cp.sessions["reset-enrich"]["metadata"]
    assert _flat_markers(meta) == {"_reset_from": "old-reset"}
    assert "_delegate_from" not in meta["model_config"]
    assert meta["model_config"] == {"provider": "new", "_reset_from": "old-reset"}


def test_ensure_historical_marker_set_is_retained_whole(primary):
    db, cp = primary
    aurora_sessions.primary_upsert_session(
        "multi", **_HISTORICAL_FORK_PAYLOAD,
        metadata={"_delegate_from": "d0", "_reset_from": "r0"})
    db.ensure_session("multi", "telegram",
                      model_config={"provider": "new", "_branched_from": "b-wrong", "_reset_from": "r-wrong"})
    meta = cp.sessions["multi"]["metadata"]
    assert _flat_markers(meta) == {"_delegate_from": "d0", "_reset_from": "r0"}
    assert meta["model_config"] == {"provider": "new", "_delegate_from": "d0", "_reset_from": "r0"}


@pytest.mark.parametrize("flat", [{}, {"_delegate_from": "d0", "_branched_from": "b0"}])
def test_ensure_nonnull_reset_only_config_is_retained(primary, flat):
    db, cp = primary
    aurora_sessions.primary_upsert_session(
        "reset-only", **_HISTORICAL_FORK_PAYLOAD, metadata={"model_config": {"_reset_from": "r0"}, **flat})
    before = json.loads(json.dumps(cp.sessions["reset-only"]["metadata"]))
    db.ensure_session("reset-only", "telegram",
                      model_config={"provider": "new", "_delegate_from": "wrong", "_branched_from": "wrong"})
    meta = cp.sessions["reset-only"]["metadata"]
    assert meta == before
    assert meta["model_config"] == {"_reset_from": "r0"}
    assert _flat_markers(meta) == flat


@pytest.mark.parametrize("flat", [{}, {"_branched_from": "b0"}])
def test_ensure_empty_config_wins_and_discards_incoming_flat_lineage(primary, flat):
    db, cp = primary
    aurora_sessions.primary_upsert_session(
        "empty-config", **_HISTORICAL_FORK_PAYLOAD, metadata={"model_config": {}, **flat})
    db.ensure_session("empty-config", "telegram",
                      model_config={"provider": "new", "_delegate_from": "wrong", "_reset_from": "wrong"})
    meta = cp.sessions["empty-config"]["metadata"]
    assert meta["model_config"] == {}
    assert _flat_markers(meta) == flat


@pytest.mark.parametrize("existing", [{}, {"model_config": None}, {"model_config": None, "_reset_from": None}])
def test_ensure_without_historical_markers_accepts_incoming_lineage(primary, existing):
    db, cp = primary
    aurora_sessions.primary_upsert_session("control", **_HISTORICAL_FORK_PAYLOAD, metadata=existing)
    db.ensure_session("control", "telegram", model_config={"provider": "new", "_delegate_from": "incoming"})
    meta = cp.sessions["control"]["metadata"]
    assert meta["model_config"] == {"provider": "new", "_delegate_from": "incoming"}
    assert _flat_markers(meta) == {"_delegate_from": "incoming"}
