"""Whatsapp bridge behavior contracts."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


# Security regressions for authenticated WhatsApp bridge IPC (#83395 / #80096).
def test_concurrent_first_use_callers_agree_on_one_persisted_token(tmp_path: Path):
    """Gateway start and a cron delivery can both touch the session first; both must end up with THE token, 0600."""
    import os
    import stat
    from plugins.platforms.whatsapp.adapter import _load_or_create_bridge_token, _read_bridge_token

    with ThreadPoolExecutor(max_workers=8) as executor:
        tokens = set(executor.map(_load_or_create_bridge_token, [tmp_path] * 8))

    assert len(tokens) == 1 and len(next(iter(tokens))) >= 32
    assert _read_bridge_token(tmp_path) == next(iter(tokens))
    if os.name != "nt":
        assert stat.S_IMODE((tmp_path / ".bridge-token").stat().st_mode) == 0o600


def test_proof_is_bound_to_both_token_and_challenge(tmp_path: Path):
    """A replayed proof (other challenge) or a short/garbage persisted token never passes."""
    from plugins.platforms.whatsapp.adapter import _bridge_auth_proof, _load_or_create_bridge_token

    assert _bridge_auth_proof("tok", "a") != _bridge_auth_proof("tok", "b")
    assert _bridge_auth_proof("tok", "a") != _bridge_auth_proof("other", "a")
    (tmp_path / ".bridge-token").write_text("truncated", encoding="utf-8")
    assert len(_load_or_create_bridge_token(tmp_path)) >= 32  # garbage replaced, never trusted


# bridge.log is rotated at bridge spawn so it cannot grow without bound (#149860).
#
# The bridge holds its stdout/stderr handle for its whole life, so the adapter rotates the file
# when it opens a fresh handle, keeping one ``.1`` generation.
def test_oversized_bridge_log_rotates_to_one_generation(tmp_path, monkeypatch):
    from plugins.platforms.whatsapp import adapter as wa

    monkeypatch.setattr(wa, "_BRIDGE_LOG_ROTATE_BYTES", 16)
    logs = tmp_path / "whatsapp"
    logs.mkdir()
    log = logs / "bridge.log"
    log.write_text("first generation, over the cap\n", encoding="utf-8")
    (logs / "bridge.log.1").write_text("oldest\n", encoding="utf-8")

    with wa._open_bridge_log(log, private=False) as fh:
        fh.write("fresh\n")

    assert log.read_text(encoding="utf-8") == "fresh\n"
    assert (logs / "bridge.log.1").read_text(encoding="utf-8") == "first generation, over the cap\n"
    assert sorted(p.name for p in logs.iterdir()) == ["bridge.log", "bridge.log.1"]


def test_small_bridge_log_keeps_appending(tmp_path):
    from plugins.platforms.whatsapp import adapter as wa

    log = tmp_path / "bridge.log"
    log.write_text("earlier run\n", encoding="utf-8")

    with wa._open_bridge_log(log, private=False) as fh:
        fh.write("this run\n")

    assert log.read_text(encoding="utf-8") == "earlier run\nthis run\n"
    assert not (tmp_path / "bridge.log.1").exists()
