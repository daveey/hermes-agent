"""Receiving authority survives delivery rewriting and precedes every steer publication."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.sender_roles.policy import for_event
from gateway.session import SessionContext, SessionSource
from gateway.session_context import current_sender_authority
from gateway.session_identity import RoutingIdentity
from gateway.whatsapp_identity import register_bridge_session_dir


def _runner(platform, **extra):
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={platform: PlatformConfig(enabled=True, extra=extra)})
    runner.adapters = {}
    return runner


def _source(platform=Platform.DISCORD, uid="member-id", **kw):
    return SessionSource(platform=platform, chat_id="chat", chat_type="group", shared_session=True,
                         user_id=uid, user_name="Owner", **kw)


@pytest.mark.parametrize("uid,role", [("runtime-owner", "member"), ("runtime-admin", "member"),
                                      ("bot-owner", "owner"), ("bot-admin", "admin")])
def test_shared_turn_binds_receiving_policy_not_routed_runtime(tmp_path, uid, role):
    runner = _runner(Platform.DISCORD)
    runner.config.multiplex_profiles = True
    runner._primary_profile_name = "default"
    runner._profile_configs = {
        "bot": GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(enabled=True, extra={
            "allow_owner_from": ["bot-owner"], "group_allow_admin_from": ["bot-admin"]})}),
        "runtime": GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(enabled=True, extra={
            "allow_owner_from": ["runtime-owner"], "group_allow_admin_from": ["runtime-admin"]})}),
    }
    source = _source(uid=uid, profile="runtime")
    source._identity = RoutingIdentity("bot", "runtime", tmp_path / "bot", tmp_path / "runtime")
    event = MessageEvent(source=source, text="hello")
    label = runner._prefix_inbound_sender_context(event, source, "hello")
    assert f"verified role: {role}" in label
    context = SessionContext(source, [], {}, actor_user_id=uid, turn_event=event)
    with runner._session_env_scope(context):
        assert current_sender_authority().role == role
        assert current_sender_authority().transport_profile == "bot"


def test_delivery_rewrite_cannot_promote_messaging_actor_to_native_owner(monkeypatch):
    runner = _runner(Platform.DISCORD)
    source = _source()
    event = MessageEvent(source=source, text="hello")
    local_delivery = SessionSource(platform=Platform.LOCAL, chat_id="detached")
    monkeypatch.setattr("gateway.session_detached.session_env_source", lambda *args: local_delivery)
    with runner._session_env_scope(SessionContext(source, [], {}, turn_event=event)):
        assert current_sender_authority().role == "member"
        assert current_sender_authority().platform == "discord"
    with runner._session_env_scope(SessionContext(local_delivery, [], {})):
        assert current_sender_authority().role == "owner"


def test_non_whatsapp_owner_ids_are_exact_not_phone_normalized():
    runner = _runner(Platform.DISCORD, allow_owner_from=["15550001"])
    source = _source(uid="15550001")
    event = MessageEvent(source=source, text="hello")
    assert for_event(runner, event).role == "owner"
    source.user_id = "+15550001"
    assert for_event(runner, event).role == "member"


@pytest.mark.parametrize("platform", [Platform.WHATSAPP, Platform.WHATSAPP_CLOUD])
def test_whatsapp_owner_requires_receiving_bridge_namespace_mapping(tmp_path, platform):
    runner = _runner(platform, allow_owner_from=["15550001"])
    runner.config.multiplex_profiles = True
    runner._primary_profile_name = "bot"
    bot, routed = tmp_path / "bot", tmp_path / "runtime"
    bot.mkdir()
    routed.mkdir()
    register_bridge_session_dir(bot, bot)
    register_bridge_session_dir(routed, routed)
    source = _source(platform, uid="15550001@lid", profile="runtime")
    source._identity = RoutingIdentity("bot", "runtime", bot, routed)
    event = MessageEvent(source=source, text="hello")
    assert for_event(runner, event).role == "member"  # same digits, wrong namespace
    # Only the receiving bridge can attest a LID alias, not the routed profile's file.
    source.user_id = "90001@lid"
    (routed / "lid-mapping-90001_reverse.json").write_text('"15550001"')
    assert for_event(runner, event).role == "member"
    (bot / "lid-mapping-90001_reverse.json").write_text('"15550002"')
    assert for_event(runner, event).role == "member"
    (bot / "lid-mapping-90001_reverse.json").write_text('"15550001"')
    with runner._session_env_scope(SessionContext(source, [], {}, actor_user_id=source.user_id, turn_event=event)):
        assert current_sender_authority().role == "owner"
    assert for_event(runner, event).role == "owner"
    source.user_id = "15550001@s.whatsapp.net"
    assert for_event(runner, event).role == "owner"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["slash", "priority", "busy"])
@pytest.mark.parametrize("uid,expected", [("member-id", "member"), ("owner-id", "owner")])
async def test_real_steer_entrypoints_revoke_before_parent_and_child_publication(monkeypatch, route, uid, expected):
    runner = _runner(Platform.DISCORD, allow_owner_from=["owner-id"])
    source = _source(uid="owner-id")
    opener = MessageEvent(source=source, text="start")
    incoming = MessageEvent(source=replace(source, user_id=uid), text="/steer next" if route == "slash" else "next")
    observations = []

    def publish(target, text):
        # This callback is the actual queue publication boundary, before the later fold.
        observations.append((target, current_sender_authority().role, text))
        return True

    child = SimpleNamespace(steer=lambda text: publish("child", text))
    parent = SimpleNamespace(steer=lambda text: publish("parent", text), _active_children=[child])
    turn = SimpleNamespace(agent=parent, running_event=lambda: opener)
    state = SimpleNamespace(turn=turn)
    monkeypatch.setattr(runner, "_session_state", lambda _: state)
    monkeypatch.setattr(runner, "_peek_session_state", lambda _: state)
    monkeypatch.setattr(runner, "_fold_into_running_turn", lambda *args: None)
    async def release(*args):
        return None
    monkeypatch.setattr(runner, "_release_clarify_owning_turn", release)
    with runner._session_env_scope(SessionContext(source, [], {}, actor_user_id="owner-id", turn_event=opener)):
        if route == "slash":
            await runner._busy_steer_command(incoming, "key", incoming.source)
        elif route == "priority":
            runner._hm_busy_steer(incoming, parent, "key")
        else:
            assert runner._try_agent_verb(parent, "steer", "next", "key", event=incoming)
    assert [(target, role) for target, role, _ in observations] == [("parent", expected), ("child", expected)]
    assert observations[0][2] == observations[1][2]
    assert "verified role: " + ("member" if uid == "member-id" else "owner") in observations[0][2]
