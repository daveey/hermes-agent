"""Applied steer rows must remain auditable when native compaction folds them away."""

from unittest.mock import MagicMock, patch
from types import SimpleNamespace

import pytest

from agent.agent_runtime_helpers import apply_pending_steer_to_tool_results
from agent.conversation_compression import CompressionCommitFence
from agent.prompt_builder import STEER_DISPLAY_KIND, format_steer_marker
from persistence.conversation.messages import ConversationRequest
from run_agent import AIAgent
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures import storage_handles


close_storage_handles = storage_handles.close_storage_handles


STEER = "Keep the compatibility controls; do not publish the private compaction contents."


def _round(index):
    call_id = f"call-{index}"
    return [
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function", "function": {"name": "terminal", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": call_id, "content": f"result {index} " + "x " * 1200},
    ]


@pytest.fixture
def native_agent(tmp_path, close_storage_handles):
    db = storage_handles.storage_handle(tmp_path)
    seed_session(db, "sid", "cli", model="test/model")
    seed_messages(db, "sid", {"role": "user", "content": "Investigate compatibility, then report."})
    agent = AIAgent(
        api_key="test-key", base_url="https://openrouter.ai/api/v1", model="test/model",
        quiet_mode=True, persistence=db, session_id="sid", skip_context_files=True, skip_memory=True,
        enabled_toolsets=["terminal"],
    )
    agent._compression_feasibility_checked = True
    messages = conversation(db, "sid", ConversationRequest(include_row_ids=True))
    agent._persist_user_message_idx = 0
    yield agent, db, messages



def _raw(db):
    with raw_holder(db)._read_ctx() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT session_id, role, content, display_kind, active, compacted FROM messages ORDER BY id"
        )]


def _compress(agent, messages):
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = "## Goal\nInvestigate compatibility.\n## Progress\nEarlier tools completed."
    with patch("agent.context_compressor.call_llm", lambda **_kwargs: response):
        return agent._compress_context(
            messages, "sys", approx_tokens=120_000, force=True, commit_fence=CompressionCommitFence(),
        )[0]


@pytest.mark.parametrize("in_place", [True, False], ids=["in-place", "rotation"])
@pytest.mark.parametrize("folded", [True, False], ids=["summarized", "carried"])
def test_applied_steer_survives_native_compaction_in_raw_rows(native_agent, in_place, folded):
    agent, db, messages = native_agent
    agent.compression_in_place = in_place
    messages.extend(_round(0))
    assert agent.steer(STEER) is True
    apply_pending_steer_to_tool_results(agent, messages, 1)
    applied = messages[-1]
    assert applied["display_kind"] == STEER_DISPLAY_KIND
    if folded:
        # Inside the summarized window, not a verbatim tail or the newest user anchor.
        for index in range(1, 10):
            messages.extend(_round(index))
        messages.append({"role": "user", "content": "Now give the final compatibility verdict."})
    else:
        # Enough older context to compact while the just-applied steer stays in the tail.
        messages[1:1] = [row for index in range(1, 10) for row in _round(index)]
    assert not any(row["display_kind"] == STEER_DISPLAY_KIND for row in _raw(db))

    compacted = _compress(agent, messages)

    assert len(compacted) < len(messages)
    assert bool(agent._last_compaction_in_place) is in_place
    rows = [row for row in _raw(db) if row["display_kind"] == STEER_DISPLAY_KIND]
    assert rows, "successful steer vanished from both active and inactive raw rows"
    assert any(row["content"] == format_steer_marker(STEER).lstrip() for row in rows)
    if in_place:
        if folded:
            assert any(row["active"] == 0 and row["compacted"] == 1 for row in rows)
        assert agent.session_id == "sid"
    else:
        assert agent.session_id != "sid"
        assert any(row["session_id"] == "sid" for row in rows)
    # Ordinary turn persistence must not reinsert the compacted generation or the archived steer.
    before = _raw(db)
    assert agent._flush_messages_to_session_db(compacted) is True
    assert _raw(db) == before


@pytest.mark.parametrize("state", ["queued", "failed"])
def test_unapplied_steer_is_not_fabricated_by_compaction(native_agent, state):
    agent, db, messages = native_agent
    text = STEER if state == "queued" else "   "
    assert agent.steer(text) is (state == "queued")
    for index in range(10):
        messages.extend(_round(index))
    _compress(agent, messages)
    assert not any(row["display_kind"] == STEER_DISPLAY_KIND for row in _raw(db))
    assert agent._drain_pending_steer() == (STEER if state == "queued" else None)


def test_failed_steer_flush_aborts_before_summary_and_keeps_live_input(native_agent, monkeypatch):
    agent, db, messages = native_agent
    messages.extend(_round(0))
    assert agent.steer(STEER) is True
    apply_pending_steer_to_tool_results(agent, messages, 1)
    before = _raw(db)
    monkeypatch.setattr(agent, "_flush_messages_to_session_db", lambda *_args, **_kwargs: False)
    with patch.object(agent.context_compressor, "compress") as summary:
        with pytest.raises(RuntimeError, match="applied steer rows are durable"):
            _compress(agent, messages)
        summary.assert_not_called()
    assert messages[-1]["content"] == format_steer_marker(STEER).lstrip()
    assert _raw(db) == before
    assert db.coordination.get_compression_lock_holder(session_id="sid") is None


def test_rotation_keeps_its_existing_best_effort_parent_flush(native_agent, monkeypatch):
    agent, db, messages = native_agent
    agent.compression_in_place = False
    for index in range(10):
        messages.extend(_round(index))
    assert agent.steer(STEER) is True
    apply_pending_steer_to_tool_results(agent, messages, 1)
    monkeypatch.setattr(agent, "_flush_messages_to_session_db", lambda *_args, **_kwargs: False)
    compacted = _compress(agent, messages)
    assert agent.session_id != "sid"
    assert len(compacted) < len(messages)
    assert any(row["display_kind"] == STEER_DISPLAY_KIND for row in _raw(db))


@pytest.mark.parametrize("message", [
    None,
    {"role": "tool", "display_kind": "steer"},
    {"role": "user", "content": format_steer_marker(STEER)},
    {"role": "user", "display_kind": "steer", "_db_persisted": True},
])
def test_only_unpersisted_typed_user_steers_trigger_a_flush(message):
    from agent.conversation_compression_archive import flush_applied_steers_before_compaction

    agent = SimpleNamespace(_session_db=object(), _flush_messages_to_session_db=MagicMock())
    flush_applied_steers_before_compaction(agent, [message])
    agent._flush_messages_to_session_db.assert_not_called()


@pytest.mark.parametrize("disabled,db", [(True, object()), (False, None)])
def test_nonpersisting_agents_do_not_write_steer_history(disabled, db):
    from agent.conversation_compression_archive import flush_applied_steers_before_compaction

    agent = SimpleNamespace(_session_db=db, _persist_disabled=disabled, _flush_messages_to_session_db=MagicMock())
    flush_applied_steers_before_compaction(agent, [{"role": "user", "display_kind": "steer"}])
    agent._flush_messages_to_session_db.assert_not_called()


@pytest.mark.parametrize("current_idx,expected_prefix", [(0, 0), (1, 1), (99, 1), (None, 0), (-1, 0), (True, 0)])
def test_preflush_prefix_cannot_mark_an_applied_steer_as_already_durable(current_idx, expected_prefix):
    from agent.conversation_compression_archive import flush_applied_steers_before_compaction

    messages = [{"role": "user", "content": "old"}, {"role": "user", "display_kind": "steer"}]
    agent = SimpleNamespace(
        _session_db=object(), _persist_user_message_idx=current_idx,
        _flush_messages_to_session_db=MagicMock(return_value=True),
    )
    flush_applied_steers_before_compaction(agent, messages)
    agent._flush_messages_to_session_db.assert_called_once_with(
        messages, conversation_history=messages[:expected_prefix])


@pytest.mark.parametrize("flush_result", [False, None])
def test_preflush_requires_positive_durable_acknowledgement(flush_result):
    from agent.conversation_compression_archive import flush_applied_steers_before_compaction

    agent = SimpleNamespace(_session_db=object(), _flush_messages_to_session_db=MagicMock(return_value=flush_result))
    with pytest.raises(RuntimeError, match="applied steer rows are durable"):
        flush_applied_steers_before_compaction(agent, [{"role": "user", "display_kind": "steer"}])
