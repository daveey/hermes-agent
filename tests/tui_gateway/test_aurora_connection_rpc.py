"""``aurora.connection``: the resolved Aurora control-plane URL + bearer token for the focused profile.

Desktop mounts AuroraDrawer with no legacy board IPC and talks to Aurora over HTTP/SSE itself; this RPC
is the only thing it asks the backend. Resolution must match ``hermes_cli.control_plane`` (env aliases
beat ``control_plane.url``; ``control_plane.token_env`` names an env var), run in the requested
profile's secret scope, and read no board state.
"""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import pytest

import hermes_yaml as yaml
from agent.secret_scope import set_multiplex_active
from hermes_cli import control_plane
from tui_gateway import server

URL_ALIASES = (
    "HERMES_AURORA_PUBLIC_URL",
    "HERMES_CONTROL_PLANE_PUBLIC_URL",
    "HERMES_CONTROL_PLANE_URL",
    "HERMES_AURORA_CP_URL",
)
TOKEN_ALIASES = ("HERMES_CONTROL_PLANE_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_AURORA_CP_TOKEN")


def _call(params: dict | None = None) -> dict:
    return server.handle_request({"jsonrpc": "2.0", "id": 7, "method": "aurora.connection", "params": params or {}})


def _result(params: dict | None = None):
    resp = _call(params)
    assert "error" not in resp, resp.get("error")
    return resp["result"]["connection"]


def _write_config(home: Path, section: dict | None) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(yaml.safe_dump({"control_plane": section} if section else {}), encoding="utf-8")


@pytest.fixture
def launch(tmp_path, monkeypatch):
    """A launch home with no Aurora env at all; ``profiles/bot`` exists beside it."""
    home = tmp_path / ".hermes"
    (home / "profiles" / "bot").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(server, "_hermes_home", home)
    for name in (*URL_ALIASES, *TOKEN_ALIASES, "AURORA_DRAWER_TOKEN", "BOT_AURORA_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return home


def test_unconfigured_is_null(launch):
    assert _result() is None


def test_config_url_and_token_env_resolve(launch, monkeypatch):
    _write_config(launch, {"url": "https://aurora.example/", "token_env": "AURORA_DRAWER_TOKEN"})
    monkeypatch.setenv("AURORA_DRAWER_TOKEN", "tok-from-named-env")

    assert _result() == {"base_url": "https://aurora.example", "token": "tok-from-named-env"}


def test_url_without_token_is_a_connection_with_null_token(launch):
    _write_config(launch, {"url": "https://aurora.example"})

    assert _result() == {"base_url": "https://aurora.example", "token": None}


def test_token_without_url_is_still_unconfigured(launch, monkeypatch):
    monkeypatch.setenv("HERMES_CONTROL_PLANE_TOKEN", "orphan")

    assert _result() is None


@pytest.mark.parametrize("alias", URL_ALIASES)
def test_url_env_aliases_beat_config(launch, monkeypatch, alias):
    _write_config(launch, {"url": "https://from-config.example"})
    monkeypatch.setenv(alias, "  https://from-env.example/  ")

    assert _result()["base_url"] == "https://from-env.example"


@pytest.mark.parametrize("alias", TOKEN_ALIASES)
def test_token_env_aliases_beat_token_env(launch, monkeypatch, alias):
    _write_config(launch, {"url": "https://aurora.example", "token_env": "AURORA_DRAWER_TOKEN"})
    monkeypatch.setenv("AURORA_DRAWER_TOKEN", "named")
    monkeypatch.setenv(alias, "alias-token")

    assert _result()["token"] == "alias-token"


def test_alias_precedence_matches_control_plane(launch, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "https://second.example")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", "https://first.example")
    monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "t3")
    monkeypatch.setenv("HERMES_CP_API_TOKEN", "t2")

    assert _result() == {"base_url": control_plane.configured_url(), "token": control_plane.configured_token()}
    assert _result() == {"base_url": "https://first.example", "token": "t2"}

    monkeypatch.setenv("HERMES_CONTROL_PLANE_PUBLIC_URL", "https://public-second.example")
    assert _result() == {"base_url": "https://public-second.example", "token": "t2"}
    monkeypatch.setenv("HERMES_AURORA_PUBLIC_URL", "https://public-first.example")
    assert _result() == {"base_url": "https://public-first.example", "token": "t2"}


def test_public_url_beats_loopback_cp_url_for_remote_ssh_desktop(launch, monkeypatch):
    """EC2 hub keeps HERMES_AURORA_CP_URL=http://127.0.0.1:8780 for local Python processes
    while advertising HERMES_AURORA_PUBLIC_URL or control_plane.public_url to SSH Desktop clients."""
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
    (launch / "aurora-cp.env").write_text(
        "HERMES_AURORA_CP_URL=http://127.0.0.1:8780\n"
        "HERMES_AURORA_PUBLIC_URL=http://100.104.201.88:8780/\n"
        "HERMES_CP_API_TOKEN=hub-tok\n",
        encoding="utf-8",
    )
    assert _result() == {"base_url": "http://100.104.201.88:8780", "token": "hub-tok"}

    # config.yaml control_plane.public_url also beats private/loopback HERMES_AURORA_CP_URL and control_plane.url
    (launch / "aurora-cp.env").write_text(
        "HERMES_AURORA_CP_URL=http://127.0.0.1:8780\nHERMES_CP_API_TOKEN=hub-tok\n",
        encoding="utf-8",
    )
    _write_config(
        launch,
        {
            "url": "http://127.0.0.1:8780",
            "public_url": "http://100.104.201.88:8780/",
        },
    )
    assert _result() == {"base_url": "http://100.104.201.88:8780", "token": "hub-tok"}


def test_dotenv_of_the_profile_supplies_the_token(launch):
    """A token only in the profile's ``.env`` (not the process env) resolves: config.get never could."""
    _write_config(launch, {"url": "https://aurora.example", "token_env": "AURORA_DRAWER_TOKEN"})
    (launch / ".env").write_text("AURORA_DRAWER_TOKEN=dotenv-token\n", encoding="utf-8")

    assert _result()["token"] == "dotenv-token"


@pytest.fixture
def hosted(launch, monkeypatch):
    """Multi-profile hosting active the way ``hermes serve`` activates it: ``bot`` is a secondary home."""
    import tui_gateway.launch_profile_policy as policy

    monkeypatch.setattr(policy, "_snapshot", None)
    policy.activate_multi_profile_hosting()
    try:
        yield launch, launch / "profiles" / "bot"
    finally:
        set_multiplex_active(False)


def test_profiles_resolve_their_own_url_and_token_under_multiplex(hosted, monkeypatch):
    launch, bot = hosted
    _write_config(launch, {"url": "https://launch.example", "token_env": "AURORA_DRAWER_TOKEN"})
    (launch / ".env").write_text("AURORA_DRAWER_TOKEN=launch-token\n", encoding="utf-8")
    _write_config(bot, {"url": "https://bot.example", "token_env": "BOT_AURORA_TOKEN"})
    (bot / ".env").write_text("BOT_AURORA_TOKEN=bot-token\nHERMES_CP_API_TOKEN=bot-alias-token\n", encoding="utf-8")
    environ_before = dict(os.environ)

    assert _result({"profile": "bot"}) == {"base_url": "https://bot.example", "token": "bot-alias-token"}
    assert _result() == {"base_url": "https://launch.example", "token": "launch-token"}
    assert dict(os.environ) == environ_before


def test_secondary_never_sees_the_launch_profiles_process_env(hosted, monkeypatch):
    """The launch process env holds a URL + token; the secondary configured neither, so it is null
    (and its ``token_env`` naming a launch-only variable resolves to nothing)."""
    _launch, bot = hosted
    import tui_gateway.launch_profile_policy as policy

    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", "https://launch-env.example")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_TOKEN", "launch-env-token")
    monkeypatch.setenv("AURORA_DRAWER_TOKEN", "launch-only")
    monkeypatch.setattr(policy, "_snapshot", None)
    policy.capture_launch_env()
    _write_config(bot, {"url": "https://bot.example", "token_env": "AURORA_DRAWER_TOKEN"})

    assert _result({"profile": "bot"}) == {"base_url": "https://bot.example", "token": None}
    _write_config(bot, None)
    assert _result({"profile": "bot"}) is None
    assert _result() == {"base_url": "https://launch-env.example", "token": "launch-env-token"}


def test_unknown_profile_is_a_typed_error_not_the_launch_profile(launch):
    _write_config(launch, {"url": "https://launch.example"})
    resp = _call({"profile": "nope"})

    assert "result" not in resp
    assert resp["error"]["code"] == 4064


def test_unknown_param_is_rejected(launch):
    resp = _call({"token": "x"})

    assert resp["error"]["code"] == 4000


def test_failure_never_echoes_the_token(launch, monkeypatch):
    _write_config(launch, {"url": "https://aurora.example"})
    monkeypatch.setenv("HERMES_CONTROL_PLANE_TOKEN", "super-secret-token")

    def boom(*_a, **_k):
        raise RuntimeError("super-secret-token leaked")

    monkeypatch.setattr(control_plane, "configured_token", boom)
    resp = _call()

    assert resp["error"]["code"] == 5091
    assert "super-secret-token" not in repr(resp)


def test_no_board_modules_are_imported_or_read(launch, monkeypatch):
    """Zero legacy board IPC: answering touches neither the local kanban store nor the Aurora client."""
    _write_config(launch, {"url": "https://aurora.example"})
    board_before = {m for m in sys.modules if "kanban" in m or m.startswith("hermes_cli.control_plane_client")}
    monkeypatch.setattr(control_plane.ControlPlaneClient, "__init__",
                        lambda *a, **k: pytest.fail("aurora.connection must not open a control-plane client"))

    assert _result()["base_url"] == "https://aurora.example"
    assert {m for m in sys.modules if "kanban" in m or m.startswith("hermes_cli.control_plane_client")} == board_before
    assert not (launch / "kanban.db").exists()


def test_handler_source_has_no_board_or_network_imports():
    tree = ast.parse((Path(server.__file__).parent / "methods_aurora.py").read_text(encoding="utf-8"))
    imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not [m for m in imported if "kanban" in m or "urllib" in m or "requests" in m or "httpx" in m]


def test_method_is_declared_in_the_contract_and_registered():
    from tui_gateway.contracts import METHODS

    assert "aurora.connection" in METHODS
    assert "aurora.connection" in server._methods
