"""Slack ``chat.update`` caps text at ~4,000 UTF-8 bytes; streamed finals must still land whole."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from tests.gateway.test_slack import SlackAdapter, _StreamExpiredError


@pytest.fixture()
def adapter():
    a = SlackAdapter(PlatformConfig(enabled=True, token="***"))
    a._app = MagicMock()
    a._app.client = AsyncMock()
    a._bot_user_id = "U_BOT"
    a._running = True
    a.handle_message = AsyncMock()
    return a


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", ["a", "界🙂"])
@pytest.mark.parametrize("rich_blocks", [False, True])
async def test_streaming_final_edit_preserves_utf8_overflow(adapter, unit, rich_blocks):
    # The minimal CI environment stubs the optional SDK; preserve its error shape there.
    try:
        from slack_sdk.errors import SlackApiError
    except ImportError:
        SlackApiError = _StreamExpiredError

    text = unit * 1600 + " final tail"
    if len(text.encode("utf-8")) <= 4500:
        text = unit * 5000 + " final tail"
    messages = {"ts1": "preview▉"}
    rejected = []

    async def update(**kwargs):
        if len(kwargs["text"].encode("utf-8")) > 4000:
            rejected.append(kwargs)
            raise SlackApiError("too long", {"ok": False, "error": "msg_too_long"})
        messages[kwargs["ts"]] = kwargs["text"]
        return {"ok": True}

    async def post(**kwargs):
        ts = f"ts{len(messages) + 1}"
        messages[ts] = kwargs["text"]
        assert kwargs["thread_ts"] == "root"
        return {"ok": True, "ts": ts}

    adapter.config.extra["rich_blocks"] = rich_blocks
    adapter._app.client.chat_update = AsyncMock(side_effect=update)
    adapter._app.client.chat_postMessage = AsyncMock(side_effect=post)
    metadata = {"thread_id": "root"}
    for frame in (text[:600] + "▉", text + "▉"):
        assert (await adapter.edit_message("C123", "ts1", frame, metadata=metadata)).success
    adapter._app.client.chat_postMessage.assert_not_awaited()
    # Exercise the consumer's finalize gate too: an identical, cursor-free preview
    # still needs a final edit to publish the tail, and must not publish it twice.
    from gateway.stream_consumer import GatewayStreamConsumer

    consumer = GatewayStreamConsumer(adapter, "C123", metadata=metadata)
    consumer._message_id = "ts1"
    assert await consumer._send_or_edit(text)
    assert await consumer._send_or_edit(text, finalize=True)
    assert consumer._last_edit_overflowed
    assert consumer._message_id == list(messages)[-1]
    assert not rejected
    assert "".join(messages.values()) == adapter.format_message(text)
    assert all("▉" not in message for message in messages.values())
