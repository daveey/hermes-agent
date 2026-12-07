"""Bedrock dispatch preserves binary carriers and provider usage in raw traces."""
import base64
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent import bedrock_adapter, calltrace
from agent.calltrace_hooks import recorder
from agent.chat_completion_helpers import _bedrock_converse_call
from tests.agent.test_calltrace_integration import _bound_agent, _records


@pytest.mark.parametrize("streaming", [False, True])
def test_bedrock_binary_carriers_and_usage(tmp_path, monkeypatch, streaming):
    agent, directory = _bound_agent(tmp_path, monkeypatch)
    sealed = bytes(range(256))
    payload = {"modelId": "fixture", "messages": [
        {"role": "user", "content": [bedrock_adapter._image_block_from_data_url(
            "data:image/png;base64,YWJj")]},
        {"role": "assistant", "content": bedrock_adapter._replay_ordered_blocks([
            {"reasoningContent": {"redactedContentBase64": base64.b64encode(sealed).decode("ascii")}}])},
    ]}
    original = deepcopy(payload)
    sent_sealed = payload["messages"][1]["content"][0]["reasoningContent"]["redactedContent"]
    usage = {"inputTokens": 17, "outputTokens": 4, "totalTokens": 21, "cacheReadInputTokens": 7}
    events = [
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {
            "reasoningContent": {"redactedContent": sealed}}}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": usage, "metrics": {"latencyMs": 4}}},
    ]
    seen = []

    def converse(**kwargs):
        seen.append(kwargs)
        return {"output": {"message": {"role": "assistant", "content": [{"text": "done"}]}},
                "stopReason": "end_turn", "usage": usage}

    def converse_stream(**kwargs):
        seen.append(kwargs)
        return {"stream": iter(events)}

    monkeypatch.setattr(bedrock_adapter, "_get_bedrock_runtime_client", lambda *args: SimpleNamespace(
        converse=converse, converse_stream=converse_stream))

    def dispatch(p):
        result = _bedrock_converse_call(p, stream=streaming)
        if streaming:
            consumed = list(result)
            assert consumed == events
            assert all(actual is expected for actual, expected in zip(consumed, events))
        return result

    recorder.call(agent, payload, dispatch, turn="turn")
    assert seen == [original]
    assert seen[0]["messages"][1]["content"][0]["reasoningContent"]["redactedContent"] is sent_sealed
    assert not agent._calltrace.disabled
    trace = calltrace.Trace(directory)
    rebuilt = trace.rebuild(1)
    assert base64.b64decode(rebuilt["messages"][0]["content"][0]["image"]["source"]["bytes"]) == b"abc"
    assert base64.b64decode(rebuilt["messages"][1]["content"][0]["reasoningContent"]["redactedContent"]) == sealed
    response = _records(directory / "requests.jsonl")[-1]
    assert response["kind"] == "response" and response["ok"]
    if streaming:
        assert response["usage"] == usage
        blobs = {row["h"]: row["v"] for row in _records(directory / "blobs.jsonl")}
        recorded = [blobs[h] for h in response["output"]]
        assert base64.b64decode(recorded[0]["contentBlockDelta"]["delta"]["reasoningContent"]["redactedContent"]) == sealed
        assert recorded[-1] == events[-1]
    # A binary carrier must not disable observation of subsequent sends.
    recorder.call(agent, deepcopy(original), dispatch, turn="next")
    assert len([r for r in _records(directory / "requests.jsonl") if r["kind"] == "request"]) == 2


def test_bedrock_stream_usage_without_binary(tmp_path, monkeypatch):
    agent, directory = _bound_agent(tmp_path, monkeypatch)
    usage = {"inputTokens": 17, "outputTokens": 4, "totalTokens": 21, "cacheReadInputTokens": 7}
    events = [{"messageStop": {"stopReason": "end_turn"}}, {"metadata": {"usage": usage}}]
    monkeypatch.setattr(bedrock_adapter, "_get_bedrock_runtime_client", lambda *args: SimpleNamespace(
        converse_stream=lambda **kwargs: {"stream": iter(events)}))
    consumed = recorder.call(agent, {"modelId": "fixture", "messages": []},
                             lambda p: list(_bedrock_converse_call(p, stream=True)), turn="turn")
    assert consumed == events
    assert _records(directory / "requests.jsonl")[-1]["usage"] == usage
