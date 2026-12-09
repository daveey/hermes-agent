"""Public member recall follows the gateway's real transport persistence convention."""
import json
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.sender_roles.policy import for_event
from gateway.session import SessionSource
from gateway.session_context import clear_session_vars, set_session_vars
from gateway.session_identity import RoutingIdentity, resolve_identity, transport_profile_of
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_messages
from tools.session_search_tool import session_search


@pytest.mark.parametrize("profile,multiplexed,inferred,owned", [
    ("default", False, False, True), ("named", False, False, True),
    ("default", True, False, True), ("named", True, False, True),
    ("default", True, True, False), ("named", True, True, False),
])
def test_member_public_recall_matches_producer_transport(tmp_path, profile, multiplexed, inferred, owned):
    source = SessionSource(platform=Platform.DISCORD, user_id="member-id", chat_id="dm", chat_type="dm",
                           scope_id="workspace")
    runner = SimpleNamespace(config=GatewayConfig(multiplex_profiles=multiplexed),
                             _primary_profile_name=profile, _transport_owner=lambda _: None)
    if multiplexed:
        source._identity = RoutingIdentity(profile, profile, tmp_path, tmp_path,
                                           multiplexed=True, transport_inferred=inferred)
    else:
        # Standalone producer intentionally omits the column even for a named launch profile.
        resolve_identity(source, runner=runner)
    transport = transport_profile_of(source)
    assert transport == (profile if multiplexed and not inferred else None)
    authority = for_event(runner, MessageEvent(source=source, text="recall"))
    with open_persistence(profile_scope(home=tmp_path / "store"), eager=True) as handle:
        origin = {"platform": "discord", "user_id": "member-id", "chat_type": "dm", "scope_id": "workspace"}
        for sid, uid, stored_transport in (("mine", "member-id", transport),
                                            ("other-user", "other-id", transport),
                                            ("other-bot", "member-id", "foreign")):
            handle.sessions.create(NewSession(session_id=sid, source="discord", user_id=uid,
                                              origin={**origin, "user_id": uid}, transport_profile=stored_transport))
            seed_messages(handle, sid, {"role": "user", "content": "needle " + sid})
        tokens = set_session_vars(platform="discord", sender_authority=authority)
        try:
            explicit = json.loads(session_search(session_id="mine", persistence=handle))
            assert explicit["success"] is owned
            for query in ("", "needle"):
                result = json.loads(session_search(query=query, persistence=handle))
                assert result["success"]
                assert {row["session_id"] for row in result["results"]} == ({"mine"} if owned else set())
            for sid in ("other-user", "other-bot"):
                assert not json.loads(session_search(session_id=sid, persistence=handle))["success"]
        finally:
            clear_session_vars(tokens)
