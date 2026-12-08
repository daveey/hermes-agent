"""Anthropic accounting is cumulative across start, partial delta and final SDK events."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent.calltrace_hooks import recorder
from agent.calltrace_hooks.physical import send
from tests.agent.test_anthropic_stream_fallbacks import _anthropic_agent, _Ctx
from tests.agent.test_calltrace_integration import _bound_agent, _records


_USAGE = {"input_tokens": 17, "output_tokens": 3, "cache_read_input_tokens": 9,
          "cache_creation_input_tokens": 4}


def test_main_anthropic_trace_preserves_complete_usage(tmp_path, monkeypatch):
    from anthropic import NOT_GIVEN
    from anthropic._models import construct_type_unchecked
    from anthropic.lib.streaming import MessageStream
    from anthropic.types import RawMessageStreamEvent

    bound, directory = _bound_agent(tmp_path, monkeypatch)
    raw = [construct_type_unchecked(type_=RawMessageStreamEvent, value=value) for value in (
        {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant",
          "model": "fixture", "content": [], "usage": {**_USAGE, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
    )]
    stream = MessageStream(iter(raw), output_format=NOT_GIVEN)
    agent = _anthropic_agent(lambda: _Ctx(stream))
    agent._calltrace, agent.session_id = bound._calltrace, bound.session_id
    try:
        final = recorder.call(agent, {"model": "fixture", "messages": [], "max_tokens": 8},
                              agent._interruptible_streaming_api_call, turn="turn")
        assert final.content[0].text == "hi"
        responses = [row for row in _records(directory / "requests.jsonl") if row["kind"] == "response"]
        assert len(responses) == 1 and responses[0]["ok"]
        for key, value in _USAGE.items():
            assert responses[0]["usage"][key] == getattr(final.usage, key) == value
        assert not agent._calltrace.disabled
    finally:
        agent.close()


@pytest.mark.parametrize("final_usage", [False, True])
def test_anthropic_partial_usage_merges_without_mutating_or_reading_ahead(tmp_path, monkeypatch, final_usage):
    agent, directory = _bound_agent(tmp_path, monkeypatch)
    events = [
        {"type": "message_start", "message": {"usage": {**_USAGE, "output_tokens": 0}}},
        {"type": "message_delta", "usage": {"output_tokens": 2}},
        {"type": "message_delta", "usage": {"input_tokens": None, "output_tokens": 3}},
        {"type": "message_delta", "usage": None},
        {"type": "message_stop", **({"message": {"usage": {**_USAGE, "output_tokens": 5}}}
                                   if final_usage else {})},
    ]
    original = deepcopy(events)
    consumed = []

    def chunks():
        for event in events:
            consumed.append(event)
            yield event

    def dispatch(payload):
        stream = send(payload, chunks, streaming=True)
        assert consumed == []
        for index, event in enumerate(events):
            assert next(stream) is event
            assert len(consumed) == index + 1
        with pytest.raises(StopIteration):
            next(stream)
        stream.close()
        return SimpleNamespace()

    recorder.call(agent, {"messages": [], "stream": True}, dispatch, turn="turn")
    assert events == original
    rows = _records(directory / "requests.jsonl")
    assert [row["kind"] for row in rows] == ["request", "response"]
    assert rows[-1]["usage"] == {**_USAGE, "output_tokens": 5 if final_usage else 3}
    assert rows[-1]["ok"]
