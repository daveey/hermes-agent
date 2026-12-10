"""Tts output behavior contracts."""

from tools import tts_tool
import datetime as real_datetime
from types import SimpleNamespace


# Regression tests for profile-scoped TTS default output dir (#98749).
#
# Long-lived multi-profile runtimes (dashboard console, TUI/Desktop backend,
# cron, kanban workers) must write synthesized audio into the active profile's
# ``cache/audio`` when a request is scoped via ``set_hermes_home_override()``,
# not into the launch profile's.
def test_default_output_dir_follows_contextvar_profile_override(tmp_path, monkeypatch):
    """The web server scopes profiles via set_hermes_home_override() rather
    than mutating the process env; the accessor must follow that override."""
    default_home = tmp_path / "default-home"
    profile_home = tmp_path / "profiles" / "ramona"
    default_home.mkdir(parents=True)
    profile_home.mkdir(parents=True)

    monkeypatch.setenv("HERMES_HOME", str(default_home))

    from hermes_constants import (
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    token = set_hermes_home_override(str(profile_home))
    try:
        assert tts_tool._default_output_dir() == str(
            profile_home / "cache" / "audio"
        )
    finally:
        reset_hermes_home_override(token)

    # Outside the override scope the launch home applies again.
    assert tts_tool._default_output_dir() == str(default_home / "cache" / "audio")


# Regression test for salvaged PR #43911 — microsecond TTS output timestamps.
#
# Default output paths used second-resolution ``%Y%m%d_%H%M%S`` timestamps, so
# two text_to_speech_tool calls landing in the same wall-clock second produced
# the same filename and the second synthesis overwrote the first.
def test_default_output_paths_differ_within_the_same_second(tmp_path, monkeypatch):
    stamps = iter([
        real_datetime.datetime(2026, 9, 23, 12, 0, 0, 1000),
        real_datetime.datetime(2026, 9, 23, 12, 0, 0, 2000),
    ])

    class _FrozenDateTime:
        @staticmethod
        def now():
            return next(stamps)

    monkeypatch.setattr(tts_tool, "datetime", SimpleNamespace(datetime=_FrozenDateTime))
    monkeypatch.setattr(tts_tool, "_default_output_dir", lambda: str(tmp_path))

    first, err1 = tts_tool._resolve_output_base(None, "edge", None, False)
    second, err2 = tts_tool._resolve_output_base(None, "edge", None, False)

    assert err1 is None and err2 is None
    assert first.parent == tmp_path and second.parent == tmp_path
    assert first != second, "same-second TTS calls must not share an output file (#43911)"
