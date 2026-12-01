"""Keep Aurora transient-retry dedupe bounded to main's recent-message window."""

from __future__ import annotations

import pytest

from hermes_cli import aurora_sessions
from hermes_state_messages_aurora import SessionMessagesAuroraMixin


class _Probe(SessionMessagesAuroraMixin):
    _aurora_primary = True

    def _aurora_profile_name(self):
        return "probe-profile"


@pytest.mark.parametrize("platform_id, expected", [("recent", True), ("missing", False)])
def test_platform_message_probe_reads_only_one_recent_page(monkeypatch, platform_id, expected):
    calls = []

    def get_messages(session_id, **kwargs):
        calls.append((session_id, kwargs))
        # A full page must not cause the mixin to page through the transcript.
        return {"messages": [
            {"id": i, "platform_message_id": "recent" if i == 99 else f"other-{i}"}
            for i in range(100)
        ]}

    monkeypatch.setattr(aurora_sessions, "get_messages", get_messages)
    assert _Probe().has_platform_message_id("probe-session", platform_id) is expected
    assert calls == [("probe-session", {
        "profile_name": "probe-profile", "limit": 100, "offset": 0,
        "order": "latest", "after_id": None, "channel": "all", "include_ancestors": False,
    })]


def test_sqlite_platform_message_probe_still_delegates():
    calls = []

    class Local:
        def has_platform_message_id(self, session_id, platform_message_id) -> bool:
            calls.append((session_id, platform_message_id))
            return True

    class Probe(SessionMessagesAuroraMixin, Local):
        _aurora_primary = False

    assert Probe().has_platform_message_id("local", "platform-id") is True
    assert calls == [("local", "platform-id")]
