"""Historical SQLite Kanban oracle. Never imported by production code.

Local-backend tests explicitly import ``local_kanban_oracle`` when exercising an
older consumer whose imports resolve the backend at call time. The canonical
runner isolates each file in its own process; monkeypatch restores every binding.
Aurora and retirement tests do not install this fixture.
"""
from __future__ import annotations

import importlib
from pathlib import Path
import sys

import pytest


@pytest.fixture(autouse=True)
def local_kanban_oracle(monkeypatch):
    """Bind historical consumers to the explicit oracle, never to a runtime fallback."""
    install(monkeypatch)


def install(monkeypatch, *, protected_root: Path | None = None):
    """Explicit standalone-child installation; the caller owns patch lifetime."""
    import hermes_cli
    from hermes_cli import projects_db
    from tests._fixtures.projects_store import connect as project_connect
    monkeypatch.setattr(projects_db, "connect", lambda db_path=None: project_connect(db_path or projects_db.projects_db_path()))
    # Importing conftest here re-sandboxes an explicit child fixture's home at
    # runtime, after its gateway/config modules already captured the real fixture
    # paths. Reuse its captured guard only when pytest actually loaded it.
    conftest = sys.modules.get("tests.conftest")
    if protected_root is not None:
        guard_root = protected_root.resolve()
    elif conftest is not None:
        guard_root = conftest._REAL_KANBAN_ROOT
    else:
        import os
        if os.name == "posix":
            import pwd
            guard_root = (Path(pwd.getpwuid(os.getuid()).pw_dir) / ".hermes").resolve()
        else:
            guard_root = (Path(os.environ["LOCALAPPDATA"]) / "hermes").resolve()

    modules = (
        "kanban_db", "kanban_db_connect", "kanban_db_dispatch", "kanban_db_workspace",
        "kanban_db_notify", "kanban_db_graph", "kanban_db_default_assignee",
        "kanban_db_respawn_guard", "kanban_db_boards", "kanban_db_context",
        "kanban_swarm", "kanban_transfer", "kanban_ops", "kanban_boards", "kanban",
        "kanban_notify_thread", "kanban_specify", "kanban_decompose", "kanban_output",
        "kanban_owner_recovery", "kanban_pr_acceptance_store",
    )
    loaded = {name: importlib.import_module(f"{__name__}.{name}") for name in modules}
    for name, module in loaded.items():
        monkeypatch.setattr(hermes_cli, name, module, raising=False)
        monkeypatch.setitem(sys.modules, f"hermes_cli.{name}", module)

    import agent.kanban_turn_recovery as recovery
    from tests._fixtures.kanban_recovery import worker_claim_is_live
    monkeypatch.setattr(recovery, "worker_claim_is_live", worker_claim_is_live)

    import gateway
    managed = importlib.import_module(f"{__name__}.session_kanban")
    monkeypatch.setattr(gateway, "session_kanban", managed, raising=False)
    monkeypatch.setitem(sys.modules, "gateway.session_kanban", managed)

    kbc = loaded["kanban_db_connect"]
    kb = loaded["kanban_db"]
    original_connect = kbc.connect

    def guarded_connect(db_path=None, *args, **kwargs):
        path = Path(db_path) if db_path is not None else kb.kanban_db_path(board=kwargs.get("board"))
        resolved = path.expanduser().resolve()
        if resolved.is_relative_to(guard_root):
            raise RuntimeError(
                f"kanban_write_guard: kanban DB path resolved to {resolved}, "
                f"which is under the REAL kanban root ({guard_root}). "
                "Hermetic isolation has been bypassed — refusing to write to the real ~/.hermes."
            )
        return original_connect(db_path, *args, **kwargs)

    monkeypatch.setattr(kbc, "connect", guarded_connect)
