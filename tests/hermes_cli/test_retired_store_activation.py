"""URL activation is store-local and never grants session PRIMARY authority."""
import json
import os
from dataclasses import replace

import pytest

from cron.storage.config import primary_config
from cron.storage.connection import Connection
from hermes_cli import aurora_env, aurora_pytest_guard
from hermes_cli.observability.metrics_store import aurora as metrics
from hermes_cli.project_store import aurora as projects
from persistence.core.errors import StoreUnavailable


@pytest.fixture
def home(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("HERMES_AURORA_") or key in aurora_env.URL_ENV_KEYS + aurora_env.TOKEN_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    monkeypatch.setattr(projects, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "test-token")
    return tmp_path


@pytest.mark.parametrize("primary", [None, "0", "1"])
@pytest.mark.parametrize("source", ["process", ".env", "aurora-cp.env"])
@pytest.mark.parametrize("url_key", aurora_env.AURORA_URL_ENV_KEYS)
def test_url_selects_all_retired_stores(home, monkeypatch, primary, source, url_key):
    url = "http://127.0.0.1:12345"
    if source == "process":
        monkeypatch.setenv(url_key, url)
    else:
        (home / source).write_text(f"{url_key}={url}\n")
    if primary is not None:
        monkeypatch.setenv("HERMES_AURORA_PRIMARY", primary)
    before = dict(os.environ)
    cron = primary_config(home)
    assert cron.url == url
    conn = projects.open_primary(home / "projects.db")
    assert conn.url == url
    conn.close()
    selected = metrics.primary_config(home)
    scope = "metrics-" + selected.scope
    metrics.receipt_path(home).write_text(json.dumps({"version": 1, "scope": scope}))
    assert metrics.live_config(home / "telemetry/shared_metrics/metrics.sqlite3", home=home) == replace(selected, scope=scope)
    assert dict(os.environ) == before


@pytest.mark.parametrize("flag", ["HERMES_AURORA_CRON", "HERMES_AURORA_PROJECTS", "HERMES_AURORA_SHARED_METRICS"])
@pytest.mark.parametrize("value", ["0", "false", "off", "no"])
def test_explicit_opt_out_is_subsystem_local(home, monkeypatch, flag, value):
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:12345")
    monkeypatch.setenv(flag, value)
    assert (primary_config(home) is None) == (flag == "HERMES_AURORA_CRON")
    conn = projects.open_primary(home / "projects.db")
    assert (conn is None) == (flag == "HERMES_AURORA_PROJECTS")
    if conn is not None:
        conn.close()
    assert (metrics.primary_config(home) is None) == (flag == "HERMES_AURORA_SHARED_METRICS")


def test_no_configuration_does_not_select(home):
    assert primary_config(home) is None
    assert projects.open_primary(home / "projects.db") is None
    assert metrics.primary_config(home) is None


def test_url_alias_respects_source_precedence(home, monkeypatch):
    (home / "aurora-cp.env").write_text("HERMES_AURORA_CP_URL=http://127.0.0.1:12345\n")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", "http://127.0.0.1:12346")
    assert primary_config(home).url.endswith(":12346")
    assert projects.open_primary(home / "projects.db").url.endswith(":12346")


@pytest.mark.parametrize("flag", ["HERMES_AURORA_CRON", "HERMES_AURORA_PROJECTS", "HERMES_AURORA_SHARED_METRICS"])
def test_invalid_subsystem_declaration_refuses(home, monkeypatch, flag):
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:12345")
    monkeypatch.setenv(flag, "typo")
    with pytest.raises(StoreUnavailable, match=flag):
        aurora_env.retired_store_enabled(flag, [os.environ])


@pytest.mark.parametrize("url", ["http://127.0.0.1:8780", "https://cp.invalid", "http://localhost"])
def test_transport_refuses_live_cp_before_network(home, monkeypatch, url):
    monkeypatch.setenv("HERMES_AURORA_CP_URL", url)
    monkeypatch.setenv("HERMES_TEST_ISOLATION", "1")
    def forbidden(*args, **kwargs):
        pytest.fail("live CP transport attempted")
    monkeypatch.setattr("urllib.request.build_opener", forbidden)
    conn = Connection(primary_config(home))
    with pytest.raises(StoreUnavailable, match="Refusing live Aurora"):
        conn._post("/exec", {})
    conn = projects.open_primary(home / "projects.db")
    with pytest.raises(StoreUnavailable, match="Refusing live Aurora"):
        conn._post("exec", {})


def test_real_home_files_are_not_read_under_pytest(home, monkeypatch):
    monkeypatch.setattr(aurora_pytest_guard, "real_account_hermes_root", lambda: home)
    (home / "aurora-cp.env").write_text("HERMES_AURORA_CP_URL=https://cp.invalid\n")
    assert primary_config(home) is None
    assert projects.open_primary(home / "projects.db") is None


def test_guard_keeps_ephemeral_loopback_and_explicit_test_override(home, monkeypatch):
    monkeypatch.setenv("HERMES_TEST_ISOLATION", "1")
    assert aurora_pytest_guard.live_cp_refusal_message("http://127.0.0.1:12345/exec") is None
    monkeypatch.setenv("HERMES_AURORA_ALLOW_IN_PYTEST", "1")
    assert aurora_pytest_guard.live_cp_refusal_message("https://cp.invalid/exec") is None
