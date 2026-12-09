"""File tokenizer and per-source alias precedence on the public projects path."""
import os
import sqlite3

import pytest
from persistence.core.errors import StoreUnavailable, PermanentStoreError

from hermes_cli import projects_db
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

KEYS = (
    "HERMES_AURORA_PRIMARY", "HERMES_AURORA_CP_URL", "HERMES_CONTROL_PLANE_URL",
    "HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN",
)


@pytest.fixture
def settings_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    binding = set_hermes_home_override(home)
    try:
        yield home
    finally:
        reset_hermes_home_override(binding)


@pytest.mark.parametrize("primary", ["1 # keep projects on CP", "'1' # quoted", '"true" # quoted'])
def test_dotenv_comment_never_selects_legacy_store(settings_home, primary):
    (settings_home / ".env").write_text(
        f"export HERMES_AURORA_PRIMARY={primary}\n"
        "HERMES_AURORA_CP_URL=http://127.0.0.1:1 # fixture only\n"
        "HERMES_AURORA_CP_TOKEN='fixture#token' # preserve quoted hash\n"
    )
    before = {key: os.environ.get(key) for key in KEYS}
    with projects_db.connect_closing() as conn:
        with pytest.raises(StoreUnavailable):
            projects_db.create_project(conn, name="must-not-write")
        assert conn.url == "http://127.0.0.1:1"
        assert conn.token == "fixture#token"
    assert {key: os.environ.get(key) for key in KEYS} == before
    assert not list(settings_home.glob("projects.db*"))


@pytest.mark.parametrize("token_alias", ["HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN"])
@pytest.mark.parametrize("layer", ["profile", "same-home-file", "process"])
def test_aliases_override_lower_source_canonical(settings_home, monkeypatch, token_alias, layer):
    home = settings_home
    canonical = (
        "HERMES_AURORA_PRIMARY=1\nHERMES_AURORA_CP_URL=http://127.0.0.1:2\n"
        "HERMES_AURORA_CP_TOKEN=root-fixture\n"
    )
    aliases = f"HERMES_CONTROL_PLANE_URL=http://127.0.0.1:1\n{token_alias}=override-fixture\n"
    (home / (".env" if layer == "same-home-file" else "aurora-cp.env")).write_text(canonical)
    profile = home
    if layer == "profile":
        profile = home / "profiles" / "reviewer"
        profile.mkdir(parents=True)
        (profile / "aurora-cp.env").write_text(aliases)
    elif layer == "same-home-file":
        (home / "aurora-cp.env").write_text(aliases)
    else:
        monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", "http://127.0.0.1:1")
        monkeypatch.setenv(token_alias, "override-fixture")
    binding = set_hermes_home_override(profile)
    try:
        with projects_db.connect_closing() as conn:
            assert conn.profile == ("reviewer" if layer == "profile" else "default")
            assert (conn.url, conn.token) == ("http://127.0.0.1:1", "override-fixture")
            with pytest.raises(StoreUnavailable):
                projects_db.create_project(conn, name="must-not-write")
        assert not list(profile.glob("projects.db*"))
    finally:
        reset_hermes_home_override(binding)