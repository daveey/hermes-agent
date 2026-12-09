"""Cron primary selection never falls back to SQLite; fixtures stay local."""
from __future__ import annotations

from persistence.core.errors import StoreUnavailable, PermanentStoreError

import json
import os
import sqlite3
from pathlib import Path

import pytest

from cron import delivery_queue, executions, incidents, notepad
from hermes_constants import get_hermes_home


def _activate(home):
    from cron.storage.config import primary_config
    home.mkdir(parents=True, exist_ok=True)
    config = primary_config(home)
    assert config is not None
    (home / "cron-aurora-primary.json").write_text(json.dumps({"version": 1, "scope": config.scope}))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "offline-token")
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", None)
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", None)
    monkeypatch.setattr(notepad, "NOTEPAD_FILE", None)
    monkeypatch.setattr(delivery_queue, "DELIVERY_DB", None)
    _activate(get_hermes_home())


@pytest.mark.parametrize("store,filename", [
    (executions, "executions.db"), (incidents, "executions.db"),
    (notepad, "notepad.db"), (delivery_queue, "deliveries.db"),
])
def test_primary_refusal_never_creates_sqlite(store, filename):
    path = get_hermes_home() / "cron" / filename
    conn = store._connect()
    try:
        with pytest.raises(StoreUnavailable):
            conn.execute("SELECT 1")
    finally:
        conn.close()
    assert not path.exists()


@pytest.mark.parametrize("store,override,filename", [
    (executions, "EXECUTIONS_FILE", "executions.db"),
    (incidents, "EXECUTIONS_FILE", "executions.db"),
    (notepad, "NOTEPAD_FILE", "notepad.db"),
    (delivery_queue, "DELIVERY_DB", "deliveries.db"),
])
def test_explicit_path_is_not_a_runtime_sqlite_escape(store, override, filename, tmp_path, monkeypatch):
    path = tmp_path / "fixture" / filename
    monkeypatch.setattr(store, override, path)
    with pytest.raises(StoreUnavailable, match="active home"):
        store._connect()
    assert not path.exists()


def test_notepad_clear_without_file_still_visits_primary():
    with pytest.raises(StoreUnavailable):
        notepad.clear_notepad("gone-job")


@pytest.mark.parametrize("link_kind", ["directory", "database"])
def test_symlinked_live_store_never_falls_back(tmp_path, monkeypatch, link_kind):
    home = tmp_path / "active-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    _activate(home)
    target = tmp_path / "linked-store"
    target.mkdir()
    cron_dir = home / "cron"
    if link_kind == "directory":
        cron_dir.symlink_to(target, target_is_directory=True)
    else:
        cron_dir.mkdir()
        (cron_dir / "executions.db").symlink_to(target / "executions.db")
    conn = executions._connect()
    try:
        with pytest.raises(StoreUnavailable):
            conn.execute("SELECT 1")
    finally:
        conn.close()
    assert not (target / "executions.db").exists()


@pytest.mark.parametrize("declaration", [
    "HERMES_AURORA_PRIMARY=1 # primary store",
    "export HERMES_AURORA_PRIMARY='1'",
])
@pytest.mark.parametrize("filename", [".env", "aurora-cp.env"])
def test_dotenv_primary_syntax_is_not_sqlite_fallback(tmp_path, monkeypatch, declaration, filename):
    from cron.storage.config import primary_config

    monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)
    (tmp_path / filename).write_text(declaration + "\n")
    config = primary_config(tmp_path)
    assert config is not None
    assert config.url == "http://127.0.0.1:1"
    # Parsing must not install file values in the multiplexed process environment.
    assert "HERMES_AURORA_PRIMARY" not in os.environ
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    assert primary_config(tmp_path) is None


def test_config_files_and_scope_bind_active_home(tmp_path, monkeypatch):
    from cron.storage.config import primary_config

    a, b = tmp_path / "a", tmp_path / "b"
    for home in (a, b):
        home.mkdir()
        (home / ".env").write_text("HERMES_AURORA_PRIMARY=1\n")
        (home / "aurora-cp.env").write_text(
            "HERMES_AURORA_CP_URL=http://127.0.0.1:1\nHERMES_CP_API_TOKEN=fixture\n")
    for key in ("HERMES_AURORA_PRIMARY", "HERMES_AURORA_CP_TOKEN", "HERMES_AURORA_CP_URL"):
        monkeypatch.delenv(key, raising=False)
    first = primary_config(a)
    assert first.url == "http://127.0.0.1:1" and first.token == "fixture"
    assert primary_config(a).scope == first.scope
    assert primary_config(b).scope != first.scope
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    assert primary_config(a) is None


def test_connection_transactions_and_no_replay(monkeypatch):
    from cron.storage.connection import Connection

    calls = []
    def post(self, path, body):
        calls.append((path, body))
        if path.endswith("/begin"):
            return {"tx_id": "test-tx"}
        if path.endswith("/exec"):
            return {"columns": ["id", "status"], "rows": [["one", "claimed"]], "rowcount": 1}
        return {}
    monkeypatch.setattr(Connection, "_post", post)
    conn = executions._connect()
    with conn:
        row = conn.execute("SELECT id, status FROM executions").fetchone()
        assert dict(row) == {"id": "one", "status": "claimed"}
        assert tuple(row) == ("one", "claimed") and row[0] == "one"
    assert calls[0][0].endswith("/begin")
    assert calls[1][1]["sql"] == "BEGIN IMMEDIATE"
    assert calls[-1][0].endswith("/commit")
    assert not conn.in_transaction
    with pytest.raises(ValueError):
        with conn:
            conn.execute("UPDATE executions SET status='failed'")
            raise ValueError("rollback")
    assert calls[-1][0].endswith("/rollback")
    conn.close()
    with pytest.raises(PermanentStoreError):
        conn.execute("SELECT 1")


def test_commit_uncertainty_poison_connection(monkeypatch):
    from cron.storage.connection import Connection

    calls = []
    def post(self, path, body):
        calls.append(path)
        if path.endswith("/begin"):
            return {"tx_id": "test-tx"}
        if path.endswith("/commit"):
            raise StoreUnavailable("lost response")
        return {"columns": [], "rows": [], "rowcount": 1}
    monkeypatch.setattr(Connection, "_post", post)
    conn = executions._connect()
    conn.execute("UPDATE executions SET status='failed'")
    with pytest.raises(StoreUnavailable, match="lost response"):
        conn.commit()
    with pytest.raises(PermanentStoreError):
        conn.execute("SELECT 1")
    conn.close()
    assert sum(path.endswith("/commit") for path in calls) == 1


@pytest.mark.parametrize("body", [b"[]", b"not-json"])
def test_transport_bad_response_is_closed_and_not_retried(monkeypatch, body):
    import io
    from cron.storage.connection import Connection
    from cron.storage.config import PrimaryConfig

    requests = []
    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            return io.BytesIO(body)
    monkeypatch.setattr("urllib.request.build_opener", lambda *handlers: Opener())
    conn = Connection(PrimaryConfig("http://127.0.0.1:1", "offline-token", "home-test"))
    with pytest.raises(StoreUnavailable):
        conn.execute("SELECT 1")
    with pytest.raises(PermanentStoreError):
        conn.execute("SELECT 1")
    assert len(requests) == 1
    request = requests[0]
    assert request.full_url.endswith("/hermes_cron/tx/begin")
    assert request.get_header("X-hermes-store-scope") == "home-test"
    assert request.get_header("Authorization") == "Bearer offline-token"


@pytest.mark.parametrize("status,error", [(409, PermanentStoreError), (503, StoreUnavailable)])
def test_transport_http_errors_are_sqlite_errors_without_private_body(monkeypatch, status, error):
    import io
    import urllib.error
    from cron.storage.connection import Connection
    from cron.storage.config import PrimaryConfig

    calls = []
    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            raise urllib.error.HTTPError(request.full_url, status, "refused", {}, io.BytesIO(b"private-payload"))
    monkeypatch.setattr("urllib.request.build_opener", lambda *handlers: Opener())
    conn = Connection(PrimaryConfig("http://127.0.0.1:1", "offline-token", "home-test"))
    with pytest.raises(error, match=f"HTTP {status}") as caught:
        conn.execute("SELECT 1")
    assert "private-payload" not in str(caught.value)
    assert len(calls) == 1
    conn.close()


def test_delivery_drain_does_not_skip_quarantined_primary(monkeypatch):
    from cron import scheduler

    seen = []
    monkeypatch.setattr(delivery_queue, "drain", lambda *a, **kw: seen.append(True) or 0)
    assert scheduler.drain_delivery_queue(None, None) == 0
    assert seen == [True]

@pytest.mark.parametrize("store,filename", [
    (executions, "executions.db"), (incidents, "executions.db"),
    (notepad, "notepad.db"), (delivery_queue, "deliveries.db"),
])
def test_primary_environment_without_receipt_refuses_unmigrated_home(store, filename):
    home = get_hermes_home()
    (home / "cron-aurora-primary.json").unlink()
    from cron.storage.config import primary_config
    # The importer can prepare a remote connection BEFORE live activation.
    assert primary_config(home) is not None
    with pytest.raises(StoreUnavailable, match="activation receipt"):
        store._connect()
    assert not (home / "cron" / filename).exists()


@pytest.mark.parametrize("receipt", ["not-json", "[]", "{}",
    '{"version": true, "scope": "$scope"}', '{"version": 2, "scope": "$scope"}',
    '{"version": 1, "scope": "other-home"}'])
def test_invalid_activation_receipt_fails_closed_without_sqlite(receipt):
    from cron.storage.config import primary_config
    home = get_hermes_home()
    config = primary_config(home)
    assert config is not None
    receipt = receipt.replace("$scope", config.scope)
    (home / "cron-aurora-primary.json").write_text(receipt)
    with pytest.raises(StoreUnavailable, match="cron activation receipt"):
        executions._connect()
    assert not (home / "cron" / "executions.db").exists()


def test_activation_receipt_cannot_be_copied_to_another_home(tmp_path):
    from cron.storage import connect_primary
    home = get_hermes_home()
    other = tmp_path / "other"
    other.mkdir()
    path = other / "cron" / "executions.db"
    with pytest.raises(StoreUnavailable, match="activation receipt"):
        connect_primary(path, home=other)
    (other / "cron-aurora-primary.json").write_text(
        (home / "cron-aurora-primary.json").read_text())
    with pytest.raises(StoreUnavailable, match="cron activation receipt"):
        connect_primary(path, home=other)
    _activate(other)
    assert connect_primary(path, home=other) is not None



def test_process_primary_false_still_overrides_valid_activation(monkeypatch):
    from cron.storage.config import live_primary_config
    home = get_hermes_home()
    assert live_primary_config(home) is not None
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    assert live_primary_config(home) is None


def test_unreadable_activation_receipt_does_not_reopen_sqlite():
    home = get_hermes_home()
    receipt = home / "cron-aurora-primary.json"
    receipt.unlink()
    receipt.mkdir()
    with pytest.raises(StoreUnavailable, match="cannot read cron activation receipt"):
        executions._connect()
    assert not (home / "cron" / "executions.db").exists()


def test_bom_activation_receipt_selects_same_primary():
    from cron.storage.config import live_primary_config, primary_config
    home = get_hermes_home()
    receipt = home / "cron-aurora-primary.json"
    receipt.write_bytes(b"\xef\xbb\xbf" + receipt.read_bytes())
    assert live_primary_config(home) == primary_config(home)


_TOKEN_KEYS = ("HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN")


@pytest.mark.parametrize("lower_key", _TOKEN_KEYS)
@pytest.mark.parametrize("higher_key", _TOKEN_KEYS)
@pytest.mark.parametrize("higher_source", [".env", "process"])
def test_token_source_precedence_before_alias_precedence(
        tmp_path, monkeypatch, lower_key, higher_key, higher_source):
    from cron.storage.config import primary_config

    for key in _TOKEN_KEYS:
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "aurora-cp.env").write_text(f"{lower_key}=stale-token\n")
    if higher_source == ".env":
        (tmp_path / ".env").write_text(f"{higher_key}= fresh-token \n")
    else:
        monkeypatch.setenv(higher_key, " fresh-token ")
    before = dict(os.environ)
    assert primary_config(tmp_path).token == "fresh-token"
    assert dict(os.environ) == before


@pytest.mark.parametrize("source", [".env", "process"])
def test_blank_token_aliases_fall_through_to_lower_source(tmp_path, monkeypatch, source):
    from cron.storage.config import primary_config

    for key in _TOKEN_KEYS:
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "aurora-cp.env").write_text("HERMES_CONTROL_PLANE_TOKEN=fallback-token\n")
    if source == ".env":
        (tmp_path / ".env").write_text("HERMES_AURORA_CP_TOKEN='  '\nHERMES_CP_API_TOKEN=\n")
    else:
        monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "  ")
        monkeypatch.setenv("HERMES_CP_API_TOKEN", "")
    assert primary_config(tmp_path).token == "fallback-token"


def test_same_source_token_alias_order_is_preserved(tmp_path, monkeypatch):
    from cron.storage.config import primary_config

    for key in _TOKEN_KEYS:
        monkeypatch.delenv(key, raising=False)
    (tmp_path / ".env").write_text(
        "HERMES_AURORA_CP_TOKEN=canonical\nHERMES_CP_API_TOKEN=alias\n"
        "HERMES_CONTROL_PLANE_TOKEN=legacy\n")
    assert primary_config(tmp_path).token == "canonical"

@pytest.mark.parametrize("selection", [None, "0"])
@pytest.mark.parametrize("store,filename", [
    (executions, "executions.db"), (incidents, "executions.db"),
    (notepad, "notepad.db"), (delivery_queue, "deliveries.db"),
])
def test_unselected_cron_refuses_even_with_retained_source(selection, store, filename, monkeypatch):
    home = get_hermes_home()
    path = home / "cron" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"retained legacy source")
    if selection is None:
        monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)
    else:
        monkeypatch.setenv("HERMES_AURORA_PRIMARY", selection)

    def forbidden(*args, **kwargs):
        pytest.fail("runtime cron attempted to open the retired local engine")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    with pytest.raises(StoreUnavailable, match="Aurora activation"):
        store._connect()
    assert path.read_bytes() == b"retained legacy source"
