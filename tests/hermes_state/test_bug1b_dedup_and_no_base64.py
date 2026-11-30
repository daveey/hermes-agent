"""Tests for Bug 1B: submission_id idempotent dedup and zero base64 PNGs in state.db messages.content."""

from __future__ import annotations

import base64

from agent.session_persistence import _durable_content
from agent.turn_context import _stage_turn_user_message
from hermes_state import SessionDB
from hermes_state_messages import sanitize_content_for_sql


def test_append_message_dedups_by_submission_id_and_strips_base64_with_image_ref(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    sid = "sess_1b"
    db.create_session(sid, "desktop")

    huge_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"A" * 200).decode("ascii")
    payload = [
        {"type": "text", "text": "@image:/tmp/snap.png describe this"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{huge_b64}"}},
    ]

    r1 = db.append_message(sid, "user", payload, display_metadata={"submission_id": "client-sub-42"})
    r2 = db.append_message(sid, "user", payload, display_metadata={"submission_id": "client-sub-42"})
    assert r1 == r2

    msgs = db.get_messages(sid)
    assert len(msgs) == 1
    raw_content = str(msgs[0]["content"])
    assert "@image:/tmp/snap.png" in raw_content
    assert "data:image/png;base64," not in raw_content
    assert huge_b64 not in raw_content


def test_set_user_message_content_never_writes_inline_base64_png(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    sid = "sess_1b_update"
    db.create_session(sid, "desktop")
    row_id = db.append_message(sid, "user", "@image:/tmp/pic.png hello")

    huge_b64 = "B" * 256
    dirty = [
        {"type": "text", "text": "@image:/tmp/pic.png hello"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{huge_b64}"}},
    ]
    assert db.set_user_message_content(sid, row_id, dirty) == row_id
    msgs = db.get_messages(sid)
    assert len(msgs) == 1
    assert "@image:/tmp/pic.png" in str(msgs[0]["content"])
    assert huge_b64 not in str(msgs[0]["content"])


def test_sanitize_content_for_sql_preserves_small_non_image_stub():
    stub = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]
    assert sanitize_content_for_sql(stub) == stub

    long_b64 = "C" * 1200
    with_b64 = f"prefix data:image/png;base64,{long_b64} suffix"
    cleaned = sanitize_content_for_sql(with_b64)
    assert long_b64 not in cleaned
    assert "data:image/png;base64," not in cleaned


def test_durable_content_and_stage_turn_do_not_duplicate_image_user_row(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    sid = "sess_adopt"
    db.create_session(sid, "desktop")
    img = tmp_path / "shot.png"
    img.write_bytes(b"fake")
    user_text = f"@image:{img} check ui"
    row_id = db.append_message(sid, "user", user_text)

    durable = _durable_content([
        {"type": "text", "text": user_text},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{'D' * 160}"}},
    ])
    assert "@image:" in str(durable)
    assert "[screenshot]" not in str(durable)
    assert "DDDD" not in str(durable)

    class _AgentStub:
        _session_db = db
        session_id = sid
        _queued_db_user_row = {"id": row_id, "session_id": sid, "content": user_text}

    user_msg, _pending = _stage_turn_user_message(_AgentStub(), user_text, user_text, None, None, None, None)
    assert user_msg is not None
    assert len(db.get_messages(sid)) == 1
