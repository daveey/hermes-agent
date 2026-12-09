"""Behavioral RED on the original gateway: a spoofed display label must remain member."""
import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource


@pytest.mark.asyncio
async def test_owner_display_name_does_not_confer_owner_role():
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(
        enabled=True, extra={"allow_owner_from": ["immutable-owner"]})})
    runner.adapters = {}
    runner._session_model_overrides = {}
    source = SessionSource(platform=Platform.DISCORD, chat_id="chat", chat_type="dm",
                           user_id="immutable-member", user_name="Owner")
    event = MessageEvent(source=source, text="hello", message_type=MessageType.TEXT)
    prepared = await runner._prepare_inbound_message_text(event=event, source=source, history=[])
    assert prepared is not None
    assert '**User:** "Owner" (verified role: member)' in prepared
    assert "verified role: owner" not in prepared
