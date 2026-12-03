"""Unit tests for scripts/ci/smoke_fork_parity.py."""

from __future__ import annotations

import argparse
import pathlib
from types import SimpleNamespace

from scripts.ci import smoke_fork_parity as sfp


def test_check_mods_session_panel_accepts_canonical_running(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "plugins/session-panel/dashboard/plugin_api.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "class CoreReaders:\n"
        "    _DEFAULT_LISTED_STATUSES = ('todo', 'ready', 'running', 'scheduled', 'review', 'blocked', 'triage')\n",
        encoding="utf-8",
    )
    res = sfp.check_mods_session_panel(tmp_path)
    assert res.ok is True


def test_check_mods_session_panel_rejects_in_progress_fallback(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "plugins/session-panel/dashboard/plugin_api.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "class CoreReaders:\n"
        "    _DEFAULT_LISTED_STATUSES = ('ready', 'in_progress', 'review', 'blocked', 'scheduled')\n",
        encoding="utf-8",
    )
    res = sfp.check_mods_session_panel(tmp_path)
    assert res.ok is False
    assert "in_progress" in res.detail


def test_cold_desktop_record_picks_unarchived_desktop_session() -> None:
    rows = [
        SimpleNamespace(session=SimpleNamespace(session_id="local-1")),
        SimpleNamespace(session=SimpleNamespace(session_id="20261203_010101_aaaaaa")),
    ]
    records = {
        "local-1": SimpleNamespace(archived=False, source="desktop"),
        "20261203_010101_aaaaaa": SimpleNamespace(archived=False, source="desktop"),
    }
    store = SimpleNamespace(sessions=SimpleNamespace(
        list_sessions=lambda query, window: rows,
        get=lambda sid: records.get(sid),
    ))
    sid, rec = sfp._cold_desktop_record(store, None)
    assert sid == "20261203_010101_aaaaaa"
    assert rec is records["20261203_010101_aaaaaa"]


def test_check_startup_resume_fails_when_disabled(monkeypatch) -> None:
    import hermes_cli.config as cfg_mod
    from tui_gateway import startup_resume

    monkeypatch.setattr(cfg_mod, "load_config", dict)
    monkeypatch.setattr(startup_resume, "_settings", lambda cfg: (False, 10, 10, 10))
    res = sfp.check_startup_resume()
    assert res.ok is False


def test_check_cold_aurora_archive_mutate_requires_live_gateway(monkeypatch, tmp_path) -> None:
    import gateway.owner_identity as owner_mod
    import gateway.session_mutations as mut_mod
    import hermes_cli.gateway_runtime as rt_mod
    import hermes_constants
    import persistence_assembly

    class FakeStore:
        def __init__(self) -> None:
            self.sessions = SimpleNamespace(
                list_sessions=lambda q, w: [SimpleNamespace(session=SimpleNamespace(session_id="20261203_010101_aaaaaa"))],
                get=lambda sid: SimpleNamespace(
                    archived=False, source="desktop", as_session_row=lambda: {"revision": 1, "archived": False}
                ),
            )

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", lambda home, check_drift=False: FakeStore())
    monkeypatch.setattr(owner_mod, "host_owner_subject", lambda: "owner")
    monkeypatch.setattr(mut_mod, "_authorize_control", lambda *args: None)
    monkeypatch.setattr(
        rt_mod,
        "discover_gateway_endpoint",
        lambda home, timeout=1.5: SimpleNamespace(endpoint=None, state="absent", reason_code="no_socket", detail="down"),
    )
    res = sfp.check_cold_aurora_archive(mutate=True)
    assert res.ok is False
    assert "unavailable" in res.detail


def test_run_remote_defaults_remote_home_and_quotes_args(monkeypatch) -> None:
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["input"] = kw.get("input")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(sfp.subprocess, "run", fake_run)
    args = argparse.Namespace(mods_dir=None, session_id="a b;id", mutate_gateway=False, json=True)
    rc, _ = sfp._run_remote("ubuntu@hub", args)
    assert rc == 0
    assert seen["cmd"][-2:] == ["bash", "-ls"]
    script = seen["input"]
    assert '"$HOME/code/hermes-mods"' in script
    assert "'a b;id'" in script
