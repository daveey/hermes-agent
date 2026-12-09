"""Standing host grants must not become another messaging member's consent.

Only approval decisions run here: no shell command is executed. The real gateway turn
binding, blocking approval queue and typed /approve handler are exercised together.
"""

import asyncio
from contextlib import contextmanager

import hermes_yaml as yaml
import pytest

from approval import gate
from gateway.config import GatewayConfig, Platform, PlatformConfig, load_gateway_config
from gateway.session import build_session_context
from gateway.session_context import bound_session_env, reset_session_vars, scoped_turn_actor
from hermes_constants import get_hermes_home
from tests.gateway.test_approval_requester_binding import _event, _runner

OWNER, MEMBER = "owner", "member"
COMMAND = "chmod 777 build-out"
PATTERN = "world/other-writable permissions"


@pytest.fixture(autouse=True)
def approval_home(monkeypatch):
    for key in ("HERMES_YOLO_MODE", "HERMES_INTERACTIVE", "HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION"):
        monkeypatch.delenv(key, raising=False)
    gate._gateway_queues.clear()
    gate._session_approved.clear()
    gate._permanent_approved.clear()
    gate._permanent_approved_by_home.clear()
    reset_session_vars()
    cfg = {"approvals": {"mode": "manual", "approvers": [], "approvers_only": True, "timeout": 5},
           "command_allowlist": []}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    yield
    gate._gateway_queues.clear()
    gate._session_approved.clear()
    gate._permanent_approved.clear()
    gate._permanent_approved_by_home.clear()
    reset_session_vars()


@contextmanager
def turn(runner, actor, *, event=None):
    event = event or _event("change permissions", actor, "Same display name")
    context = build_session_context(event.source, runner.config, event=event)
    context.session_key = runner._session_key_for_source(event.source)
    tokens = runner._set_session_env(context)
    try:
        yield context.session_key, event
    finally:
        runner._clear_session_env(tokens)


def configured_runner():
    return _runner({"group_allow_admin_from": [OWNER], "allow_admin_from": [OWNER],
                    "allow_from": [OWNER, MEMBER], "group_user_allowed_commands": ["approve"]})


def decide_as_owner(runner, key, prompts):
    """Real notifier -> typed member answer refused -> owner answer settles same entry."""
    def notify(data):
        prompts.append(data)
        entry = gate._gateway_queues[key][0]
        member = _event("/approve", MEMBER, "Same display name")
        owner = _event("/approve", OWNER, "Same display name")
        member.source.profile = owner.source.profile = bound_session_env("HERMES_SESSION_PROFILE") or None
        assert asyncio.run(runner._handle_approve_command(member))
        assert not entry.event.is_set(), "member must not approve their own dangerous command"
        asyncio.run(runner._handle_approve_command(owner))
        assert entry.result == "once"
    return notify


@pytest.mark.parametrize("guard", [gate.check_all_command_guards, gate.check_dangerous_command])
@pytest.mark.parametrize("grant", [PATTERN, COMMAND, "chmod 777 build*"])
def test_non_owner_reaches_real_approval_but_owner_keeps_standing_grant(guard, grant):
    runner = configured_runner()
    gate.approve_permanent(grant)
    prompts = []
    with turn(runner, MEMBER) as (key, _):
        gate.register_gateway_notify(key, decide_as_owner(runner, key, prompts))
        try:
            result = guard(COMMAND, "local")
        finally:
            gate.unregister_gateway_notify(key)
    assert result["approved"] is True
    assert len(prompts) == 1, "global grant must not bypass a member's approval"
    assert "pre_approved" not in result
    with turn(runner, OWNER):
        result = guard(COMMAND, "local")
    assert result["approved"] is True
    assert result["pre_approved"][0]["scope"] in ("permanent", "allowlist")
    assert len(prompts) == 1


def test_scan_incomplete_never_uses_stored_approval_even_for_host():
    from approval.detection.patterns import _SCAN_INCOMPLETE_DESCRIPTION
    gate.approve_permanent(_SCAN_INCOMPLETE_DESCRIPTION)
    assert not gate.is_approved("host", _SCAN_INCOMPLETE_DESCRIPTION)
    assert not gate._is_permanently_approved(_SCAN_INCOMPLETE_DESCRIPTION)


def test_non_admin_cannot_self_approve_without_any_standing_grant():
    runner = configured_runner()
    prompts = []
    with turn(runner, MEMBER) as (key, _):
        gate.register_gateway_notify(key, decide_as_owner(runner, key, prompts))
        try:
            assert gate.check_all_command_guards(COMMAND, "local")["approved"]
        finally:
            gate.unregister_gateway_notify(key)
    assert len(prompts) == 1


def test_always_session_shadow_and_mixed_sender_steering_are_not_member_consent():
    runner = configured_runner()
    gate.approve_permanent(PATTERN)
    prompts = []
    with turn(runner, OWNER) as (key, event):
        gate.approve_session(key, PATTERN)  # "always" also leaves this session copy.
        assert gate.check_all_command_guards(COMMAND, "local")["approved"]
        # The worker's copied context must observe the running event's actor invalidation.
        event.user_id = ""
        gate.register_gateway_notify(key, decide_as_owner(runner, key, prompts))
        try:
            assert gate.check_all_command_guards(COMMAND, "local")["approved"]
            from gateway.session_state import TurnState
            with scoped_turn_actor(_event("queued member", MEMBER, "Owner name"), TurnState()):
                assert gate.check_all_command_guards(COMMAND, "local")["approved"]
        finally:
            gate.unregister_gateway_notify(key)
    assert len(prompts) == 2


@pytest.mark.parametrize("present", [True, False])
@pytest.mark.parametrize("actor", [OWNER, MEMBER])
def test_receiver_profile_not_runtime_profile_decides_owner(present, actor):
    # The launch profile trusts MEMBER; the receiving profile trusts only OWNER.
    runner = _runner({"group_allow_admin_from": [MEMBER]})
    runner.config.multiplex_profiles = True
    runner._primary_profile_name = "default"
    runner._profile_configs = {"shared": GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(
        enabled=True, extra={"group_allow_admin_from": [OWNER]})})} if present else {}
    gate.approve_permanent(COMMAND)
    event = _event("change permissions", actor, "Owner name")
    event.source.profile = "shared"
    prompts = []
    with turn(runner, actor, event=event) as (key, _):
        def deny(data):
            prompts.append(data)
            gate.resolve_gateway_approval(key, "deny")
        gate.register_gateway_notify(key, deny)
        try:
            result = gate.check_all_command_guards(COMMAND, "local")
        finally:
            gate.unregister_gateway_notify(key)
    trusted = present and actor == OWNER
    assert result["approved"] is trusted
    assert len(prompts) == (0 if trusted else 1)


def test_missing_admin_policy_does_not_make_an_admitted_member_owner():
    runner = _runner()
    gate.approve_permanent(COMMAND)
    with turn(runner, MEMBER) as (key, _):
        prompts = []
        def deny(data):
            prompts.append(data)
            gate.resolve_gateway_approval(key, "deny")
        gate.register_gateway_notify(key, deny)
        try:
            assert not gate.check_all_command_guards(COMMAND, "local")["approved"]
        finally:
            gate.unregister_gateway_notify(key)
    assert len(prompts) == 1


def test_local_host_keeps_its_permanent_approval_after_messaging_turn():
    gate.approve_permanent(COMMAND)
    with turn(configured_runner(), MEMBER):
        pass
    assert gate.check_all_command_guards(COMMAND, "local")["approved"]
    assert gate.check_all_command_guards(COMMAND, "local")["pre_approved"][0]["scope"] == "allowlist"


@pytest.mark.parametrize(("users", "approvers", "enabled", "warns"), [
    ([OWNER, MEMBER], ["*"], True, True),
    (["*"], ["*"], True, True),
    ([OWNER], ["*"], True, False),
    ([OWNER, MEMBER], [], True, False),
    ([OWNER, MEMBER], [OWNER], True, False),
    ([OWNER, MEMBER], ["*"], False, False),
])
def test_real_gateway_load_warns_only_for_shared_wildcard_approvers(users, approvers, enabled, warns, caplog):
    cfg = {"approvals": {"approvers": approvers}, "platforms": {"telegram": {
        "enabled": enabled, "extra": {"allow_from": users}}}}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    load_gateway_config()
    warnings = [r for r in caplog.records if "admitted members may answer exec approvals" in r.message]
    assert bool(warnings) is warns
    if warns:
        assert len(warnings) == 1
        assert "approvals.approvers_only: true" in warnings[0].message

@pytest.mark.parametrize(("extra", "env"), [
    ({"allow_all_users": True}, {}),
    ({"allowed_roles": ["role"]}, {}),
    ({"allowed_channels": ["room"]}, {}),
    ({"group_allowed_chats": ["room"]}, {}),
    ({}, {"GATEWAY_ALLOW_ALL_USERS": "true"}),
    ({}, {"TELEGRAM_ALLOW_ALL_USERS": "true"}),
    ({}, {"GATEWAY_ALLOWED_USERS": "owner,member"}),
    ({}, {"TELEGRAM_ALLOWED_USERS": "owner,member"}),
    ({}, {"TELEGRAM_GROUP_ALLOWED_USERS": "owner,member"}),
])
def test_real_gateway_load_warns_for_other_shared_admission_forms(extra, env, monkeypatch, caplog):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    cfg = {"platforms": {"telegram": {"enabled": True, "extra": extra}}}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    load_gateway_config()
    assert any("admitted members may answer exec approvals" in r.message for r in caplog.records)


@pytest.mark.parametrize(("platform", "env_key", "env_value", "warns"), [
    ("telegram", "TELEGRAM_GROUP_ALLOWED_CHATS", "-100example", True),
    ("telegram", "TELEGRAM_GROUP_ALLOWED_CHATS", "  ,  ", False),
    ("telegram", "TELEGRAM_GROUP_ALLOWED_USERS", "-100example", True),
    ("telegram", "TELEGRAM_GROUP_ALLOWED_USERS", "member", False),
    ("discord", "DISCORD_ALLOWED_ROLES", "12345", True),
    ("discord", "DISCORD_ALLOWED_CHANNELS", "12345", True),
    ("discord", "DISCORD_ALLOWED_ROLES", "  ,  ", False),
    ("discord", "DISCORD_ALLOWED_CHANNELS", "  ,  ", False),
    ("discord", "TELEGRAM_GROUP_ALLOWED_CHATS", "-100example", False),
    ("discord", "TELEGRAM_GROUP_ALLOWED_USERS", "-100example", False),
    ("telegram", "DISCORD_ALLOWED_ROLES", "12345", False),
    ("telegram", "DISCORD_ALLOWED_CHANNELS", "12345", False),
])
def test_real_gateway_load_shared_env_admission(platform, env_key, env_value, warns, monkeypatch, caplog):
    """A single group/role/channel can admit many people; it is not a user count."""
    monkeypatch.setenv(env_key, env_value)
    cfg = {"approvals": {"approvers": ["*"]},
           "platforms": {platform: {"enabled": True}}}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    load_gateway_config()
    warnings = [r.message for r in caplog.records if "admitted members may answer exec approvals" in r.message]
    assert bool(warnings) is warns
    if warns:
        assert len(warnings) == 1
        assert env_value not in warnings[0], "admission identifiers must not be logged"


@pytest.mark.parametrize("verdict", ["approve", "escalate"])
def test_non_owner_standing_grant_falls_through_to_smart(verdict, monkeypatch):
    cfg = {"approvals": {"mode": "smart", "approvers": [], "approvers_only": True}}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    seen = []
    def assess(command, *args):
        seen.append(command)
        return verdict
    monkeypatch.setattr(gate, "_smart_verdict", assess)
    gate.approve_permanent(COMMAND)
    runner = configured_runner()
    prompts = []
    with turn(runner, MEMBER) as (key, _):
        gate.register_gateway_notify(key, decide_as_owner(runner, key, prompts))
        try:
            result = gate.check_all_command_guards(COMMAND, "local")
        finally:
            gate.unregister_gateway_notify(key)
    assert result["approved"]
    assert seen == [COMMAND]
    assert len(prompts) == (0 if verdict == "approve" else 1)


def test_dm_admin_is_not_an_owner_in_a_group():
    runner = _runner({"allow_admin_from": [MEMBER], "group_allow_admin_from": [OWNER]})
    gate.approve_permanent(COMMAND)
    prompts = []
    with turn(runner, MEMBER) as (key, _):
        gate.register_gateway_notify(key, decide_as_owner(runner, key, prompts))
        try:
            assert gate.check_all_command_guards(COMMAND, "local")["approved"]
        finally:
            gate.unregister_gateway_notify(key)
    assert len(prompts) == 1


def test_unknown_actor_cannot_use_admin_standing_grants():
    runner = configured_runner()
    event = _event("mixed senders", OWNER, "Owner name")
    event.user_id = ""
    gate.approve_permanent(COMMAND)
    prompts = []
    with turn(runner, OWNER, event=event) as (key, _):
        gate.register_gateway_notify(key, decide_as_owner(runner, key, prompts))
        try:
            assert gate.check_all_command_guards(COMMAND, "local")["approved"]
        finally:
            gate.unregister_gateway_notify(key)
    assert len(prompts) == 1


def test_messaging_without_receiver_binding_and_cron_cannot_borrow_permanent_grants():
    from gateway.session_context import clear_session_vars, set_session_vars
    gate.approve_permanent(PATTERN)
    tokens = set_session_vars(platform="telegram", user_id=MEMBER, cron_session="1")
    try:
        assert not gate.check_all_command_guards(COMMAND, "local")["approved"]
    finally:
        clear_session_vars(tokens)


@pytest.mark.asyncio
async def test_concurrent_gateway_executor_turns_do_not_share_owner_power():
    runner = configured_runner()
    gate.approve_permanent(COMMAND)
    # Different chat routes; each binding is copied by the real gateway executor seam.
    async def execute(actor):
        event = _event("permissions", actor, "Same display name")
        event.source.chat_id = actor
        with turn(runner, actor, event=event) as (key, _):
            def deny(data):
                gate.resolve_gateway_approval(key, "deny")
            gate.register_gateway_notify(key, deny)
            try:
                return await runner._run_in_executor_with_context(gate.check_all_command_guards, COMMAND, "local")
            finally:
                gate.unregister_gateway_notify(key)
    try:
        owner, member = await asyncio.gather(execute(OWNER), execute(MEMBER))
    finally:
        runner._executor.shutdown(wait=True)
    assert owner["approved"] and "pre_approved" in owner
    assert not member["approved"]
