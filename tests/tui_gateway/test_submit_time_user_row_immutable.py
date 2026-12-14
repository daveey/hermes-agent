"""Immutable Aurora rows must not get a raw precursor of the prologue's final body."""

import pytest

from agent.turn_context import _stage_turn_user_message
from persistence.aurora._backend import CAPABILITIES
from persistence.conversation.messages import ConversationRequest, TranscriptView
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import conversation
from tests.tui_gateway.test_submit_time_user_row import _desktop_session, _flush_agent
from tui_gateway import server


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("kind", ["image", "context", "plain"])
def test_submit_and_adopt_on_immutable_store(monkeypatch, tmp_path, aurora_test_peer, queued, kind):
    db = open_persistence(profile_scope(home=tmp_path))
    sid, key = _desktop_session(monkeypatch, db)
    session = server._sessions[sid]
    text = "look at @notes.md" if kind == "context" else "describe this"
    images = [str(tmp_path / "upload.png")] if kind == "image" else []
    expanded = text
    if kind == "image":
        expanded += f"\n@image:{images[0]}\n[screenshot]"
    elif kind == "context":
        expanded += "\n\n<file notes.md>todo</file>"
    assert db.capabilities.user_message_content_updates is False
    assert CAPABILITIES.user_message_content_updates is False
    updates = []
    original_update = type(db.messages).set_user_message_content

    def refuse_update(self, *args, **kwargs):
        updates.append(args)
        return original_update(self, *args, **kwargs)

    monkeypatch.setattr(type(db.messages), "set_user_message_content", refuse_update)
    try:
        if queued:
            # Queued attachments live on the envelope, not attached_images.
            envelope = {"text": text, "image_paths": images}
            server._persist_queued_user_row(session, envelope, None)
            assert "_submit_user_row" not in envelope
            server._replace_queued_user_row_for_turn(session, envelope, is_dispatching=True)
        else:
            session["attached_images"] = images
            assert server._persist_session_row_for_submit("rid", session, text, None) is None
        if kind != "plain" or queued:
            assert conversation(db, key) == []
            assert "_submit_user_row" not in session
        else:
            assert len(conversation(db, key, ConversationRequest(view=TranscriptView.ACTIVE))) == 1
        agent = _flush_agent(db, key)
        server._adopt_submit_user_row(session, agent, expanded, text)
        user_msg, _ = _stage_turn_user_message(agent, expanded, expanded, None, None, None, None)
        agent._persist_user_message_idx = 0
        agent._flush_messages_to_session_db([user_msg], [])
        agent._flush_messages_to_session_db([user_msg, {"role": "assistant", "content": "done"}], [])
        rows = conversation(db, key, ConversationRequest(view=TranscriptView.ACTIVE))
        assert [(r["role"], r["content"]) for r in rows] == [("user", expanded), ("assistant", "done")]
        assert updates == []
    finally:
        server._sessions.pop(sid, None)
        db.close()
