"""Tests for Aurora primary-mode in-place compaction (SessionDB.archive_and_compact)."""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli.aurora_sessions import AuroraRuntimeRefusal, AuroraSessionsError
from hermes_state import SessionCompressionInProgressError, SessionDB
from hermes_state_compact_aurora import _serialize_compact_message, primary_compact_session
from hermes_state_messages import CANONICAL_ROW, DB_ROW_SNAPSHOT


def _make_primary_db(tmp_path, monkeypatch) -> SessionDB:
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
    db = SessionDB(db_path=tmp_path / "state.db")
    assert getattr(db, "_aurora_primary", False) is True
    return db


def test_archive_and_compact_primary_enforces_aurora_compression_lock(tmp_path, monkeypatch):
    db = _make_primary_db(tmp_path, monkeypatch)
    sid = "sess_lock_check"

    with pytest.raises(SessionCompressionInProgressError, match="lost before commit"):
        db.archive_and_compact(
            sid,
            [{"role": "assistant", "content": "summary"}],
            lock_holder="holder-a",
        )

    assert db.try_acquire_compression_lock(sid, "holder-a", ttl_seconds=60.0)
    with pytest.raises(SessionCompressionInProgressError, match="lost before commit"):
        db.archive_and_compact(
            sid,
            [{"role": "assistant", "content": "summary"}],
            lock_holder="holder-b",
        )

    with db._aurora_coord:
        rec = db._aurora_compression_locks.get(sid)
        rec["expires_at"] = time.time() - 5.0
        db._aurora_compression_locks[sid] = rec
    with pytest.raises(SessionCompressionInProgressError, match="lost before commit"):
        db.archive_and_compact(
            sid,
            [{"role": "assistant", "content": "summary"}],
            lock_holder="holder-a",
        )


def test_archive_and_compact_primary_commits_and_stamps_row_ids(tmp_path, monkeypatch):
    db = _make_primary_db(tmp_path, monkeypatch)
    sid = "sess_compact_ok"
    assert db.try_acquire_compression_lock(sid, "holder-a", ttl_seconds=120.0)

    compacted = [
        {"role": "assistant", "content": "[SUMMARY]", "_compressed_summary": True, DB_ROW_SNAPSHOT: "old_snap"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "tc_1", "type": "function", "function": {"name": "ls", "arguments": "{}"}}],
            "reasoning": "thinking",
        },
        {"role": "tool", "tool_call_id": "tc_1", "tool_name": "ls", "content": "ok", "reasoning": "ignore_non_asst"},
        {"role": "user", "content": "latest question", "message_uid": "uid_tail_1", "_row_id": 42, CANONICAL_ROW: True},
    ]
    carried = [{"_row_id": 42, "role": "user", "content": "latest question"}]
    captured = {}

    def fake_compact(session_id, messages, **kwargs):
        captured["session_id"] = session_id
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return {"session_id": session_id, "inserted": 4, "message_ids": [101, 102, 103, 104], "cloned_ids": []}

    with patch("hermes_state_compact_aurora.primary_compact_session", side_effect=fake_compact):
        inserted = db.archive_and_compact(
            sid,
            compacted,
            model_config_patch={"_proactive_prune_rearm_tokens": None},
            watermark=50,
            lock_holder="holder-a",
            tail_count=1,
            carried_messages=carried,
            covered_ids=[10, 20, True, -1, 42],
            unresolved_held=[],
        )

    assert inserted == 4
    assert captured["session_id"] == sid
    assert captured["kwargs"]["watermark"] == 50
    assert captured["kwargs"]["tail_count"] == 1
    assert captured["kwargs"]["rewind_ids"] == [42]
    assert captured["kwargs"]["covered_ids"] == [10, 20, 42]
    assert captured["kwargs"]["model_config_patch"] == {"_proactive_prune_rearm_tokens": None}
    assert [m["_row_id"] for m in compacted] == [101, 102, 103, 104]
    assert DB_ROW_SNAPSHOT not in compacted[0]
    assert CANONICAL_ROW not in compacted[3]
    # Assistant keeps reasoning; tool message omits reasoning; tool_call_uids pair across assistant -> tool
    assert captured["messages"][1]["metadata"].get("reasoning") == "thinking"
    assert "reasoning" not in captured["messages"][2]["metadata"]
    tc_uids = captured["messages"][1]["metadata"].get("tool_call_uids")
    assert isinstance(tc_uids, dict) and "tc_1" in tc_uids
    assert captured["messages"][2]["metadata"].get("tool_call_uid") == tc_uids["tc_1"]


def test_archive_and_compact_primary_restores_preexisting_state_on_failure(tmp_path, monkeypatch):
    db = _make_primary_db(tmp_path, monkeypatch)
    sid = "sess_compact_fail"
    assert db.try_acquire_compression_lock(sid, "holder-a", ttl_seconds=120.0)

    compacted = [
        {"role": "assistant", "content": "[SUMMARY]"},
        {"role": "user", "content": "kept", "_row_id": 77, "timestamp": 1700000123.0, DB_ROW_SNAPSHOT: "snap77"},
    ]
    with patch("hermes_state_compact_aurora.primary_compact_session", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            db.archive_and_compact(sid, compacted, lock_holder="holder-a")

    assert "_row_id" not in compacted[0]
    assert "timestamp" not in compacted[0]
    assert compacted[1]["_row_id"] == 77
    assert compacted[1]["timestamp"] == 1700000123.0
    assert compacted[1][DB_ROW_SNAPSHOT] == "snap77"


def test_archive_and_compact_primary_second_lock_check_rolls_back(tmp_path, monkeypatch):
    db = _make_primary_db(tmp_path, monkeypatch)
    sid = "sess_lock_expire_mid_prep"
    assert db.try_acquire_compression_lock(sid, "holder-a", ttl_seconds=120.0)

    orig_stamp = db._stamp_tool_call_uids

    def expire_during_prep(*args, **kwargs):
        with db._aurora_coord:
            db._aurora_compression_locks.pop(sid, None)
        return orig_stamp(*args, **kwargs)

    compacted = [{"role": "assistant", "content": "[SUMMARY]"}]
    with patch.object(db, "_stamp_tool_call_uids", side_effect=expire_during_prep):
        with pytest.raises(SessionCompressionInProgressError, match="lost before commit"):
            db.archive_and_compact(sid, compacted, lock_holder="holder-a")
    assert "timestamp" not in compacted[0]


@pytest.mark.parametrize(
    "unresolved",
    [
        [{"role": "user", "content": "x", "_db_persisted": True}],
        [{"role": "user", "content": "marker-swept verbatim tail"}],
        [{"role": "user", "content": "merged", "_merged_durable_rows": 2}],
        [{"role": "assistant", "content": "retired", "_retired_row": True}],
    ],
)
def test_archive_and_compact_primary_falls_back_to_watermark_on_any_unresolved_dict(
    tmp_path, monkeypatch, unresolved
):
    db = _make_primary_db(tmp_path, monkeypatch)
    sid = "sess_unresolved"
    assert db.try_acquire_compression_lock(sid, "holder-a", ttl_seconds=120.0)

    captured = {}

    def fake_compact(session_id, messages, **kwargs):
        captured["kwargs"] = kwargs
        return {"session_id": session_id, "inserted": 1, "message_ids": [201], "cloned_ids": []}

    with patch("hermes_state_compact_aurora.primary_compact_session", side_effect=fake_compact):
        db.archive_and_compact(
            sid,
            [{"role": "assistant", "content": "[SUMMARY]"}],
            watermark=99,
            lock_holder="holder-a",
            covered_ids=[10, 20],
            unresolved_held=unresolved,
        )

    assert captured["kwargs"]["covered_ids"] is None
    assert captured["kwargs"]["watermark"] == 99


def test_archive_and_compact_primary_short_message_ids_clears_stale_row_id(tmp_path, monkeypatch):
    db = _make_primary_db(tmp_path, monkeypatch)
    sid = "sess_short_ids"
    assert db.try_acquire_compression_lock(sid, "holder-a", ttl_seconds=120.0)

    compacted = [
        {"role": "assistant", "content": "[SUM]"},
        {"role": "user", "content": "tail", "_row_id": 55},
    ]
    with patch(
        "hermes_state_compact_aurora.primary_compact_session",
        return_value={"session_id": sid, "inserted": 2, "message_ids": [301], "cloned_ids": []},
    ):
        db.archive_and_compact(sid, compacted, lock_holder="holder-a")

    assert compacted[0]["_row_id"] == 301
    assert "_row_id" not in compacted[1]


def test_primary_compact_session_http_client_and_validation(monkeypatch):
    mock_client = MagicMock()
    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"session_id": "s/1", "inserted": 2, "message_ids": [1, 2]}
    mock_client.post.return_value = ok_resp

    invalidated = []
    with (
        patch("hermes_cli.aurora_sessions._get_client", return_value=mock_client),
        patch("hermes_cli.aurora_sessions.invalidate_session_cache", side_effect=invalidated.append),
    ):
        res = primary_compact_session(
            "s/1",
            [_serialize_compact_message({"role": "user", "content": "hi"}, message_timestamp=1700000000.0)],
            watermark=10,
            tail_count=1,
            rewind_ids=[10],
            covered_ids=[8, 9, 10],
            model_config_patch={"k": None},
            profile_name="default",
        )
    assert res["inserted"] == 2
    assert invalidated == ["s/1"]
    call_args = mock_client.post.call_args
    assert call_args.args[0] == "/v1/sessions/s%2F1/compact"
    assert call_args.kwargs["json"]["covered_ids"] == [8, 9, 10]

    # Boolean inserted must be rejected (wraps in AuroraSessionsError)
    bad_resp = MagicMock()
    bad_resp.status_code = 200
    bad_resp.json.return_value = {"inserted": True}
    mock_client.post.return_value = bad_resp
    with (
        patch("hermes_cli.aurora_sessions._get_client", return_value=mock_client),
        patch("hermes_cli.aurora_sessions.invalidate_session_cache"),
    ):
        with pytest.raises(AuroraSessionsError):
            primary_compact_session("s1", [])

    # AuroraRuntimeRefusal propagates directly
    with (
        patch("hermes_cli.aurora_sessions._get_client", return_value=mock_client),
        patch("hermes_cli.aurora_sessions._raise_if_refusal", side_effect=AuroraRuntimeRefusal("stale_generation")),
    ):
        with pytest.raises(AuroraRuntimeRefusal):
            primary_compact_session("s1", [])


def test_aurora_primary_conversation_rows_and_get_messages_forward_compacted_flags(tmp_path, monkeypatch):
    db = _make_primary_db(tmp_path, monkeypatch)
    calls = []

    def fake_get_messages(sid, **kwargs):
        calls.append(kwargs)
        return {"session_id": sid, "messages": []}

    with patch("hermes_cli.aurora_sessions.get_messages", side_effect=fake_get_messages):
        db.get_messages("s1", include_inactive=False, include_compacted=True)
        db._fetch_conversation_rows(["s1"], "AND active = 1", with_session_id=False, with_compacted=False)
        db._fetch_conversation_rows(["s1"], "AND (active = 1 OR compacted = 1)", with_session_id=False, with_compacted=True)
        db._fetch_conversation_rows(["s1"], "", with_session_id=False, with_compacted=False)

    assert not calls[0].get("include_inactive") and calls[0].get("include_compacted") is True
    assert not calls[1].get("include_inactive") and not calls[1].get("include_compacted")
    assert not calls[2].get("include_inactive") and calls[2].get("include_compacted") is True
    assert calls[3].get("include_inactive") is True and not calls[3].get("include_compacted")


def test_archive_and_compact_non_primary_delegates_to_sqlite(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)
    monkeypatch.delenv("HERMES_AURORA_SESSIONS", raising=False)
    db = SessionDB(db_path=tmp_path / "sqlite_state.db")
    assert getattr(db, "_aurora_primary", False) is False
    db.create_session("sq1", source="desktop", model="gpt-6.1-sol")
    db.append_message("sq1", "user", "hello")
    inserted = db.archive_and_compact("sq1", [{"role": "assistant", "content": "sum"}])
    assert inserted == 1
    assert [m["content"] for m in db.get_messages("sq1")] == ["sum"]


def test_append_messages_batch_primary_stamps_row_id(tmp_path, monkeypatch):
    db = _make_primary_db(tmp_path, monkeypatch)
    msgs = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    with patch("hermes_cli.aurora_sessions.primary_append_message", side_effect=[501, 502]):
        n = db.append_messages_batch("s_batch", msgs)
    assert n == 2
    assert [m["_row_id"] for m in msgs] == [501, 502]
