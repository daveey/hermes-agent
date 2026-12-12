"""Retained objects and mutable consent clocks survive an online handoff."""
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from cron.storage.config import PrimaryConfig
from hermes_cli.observability import shared_metrics
from tests._fixtures.shared_metrics_store import SharedMetricsStore, _OracleConnection
from hermes_cli.observability.metrics_store import activate_empty as activation, aurora
from hermes_cli.observability.metrics_store.handoff import admission


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setattr(shared_metrics, 'get_hermes_home', lambda: tmp_path)
    monkeypatch.setattr(aurora, 'get_hermes_home', lambda: tmp_path)
    monkeypatch.setattr(activation, 'get_hermes_home', lambda: tmp_path)
    config = PrimaryConfig('http://127.0.0.1:1', 'token', 'home-test')
    monkeypatch.setattr(aurora, 'primary_config', lambda home: config)
    destination = tmp_path / 'destination.sqlite3'
    SharedMetricsStore(destination)
    connect = sqlite3.connect
    def remote(config):
        conn = connect(destination, factory=_OracleConnection)
        conn.row_factory = sqlite3.Row
        return conn
    monkeypatch.setattr(shared_metrics, 'AuroraConnection', remote)
    monkeypatch.setattr(activation, 'Connection', remote)
    publish(tmp_path)
    store = shared_metrics.SharedMetricsStore()
    return tmp_path, store, destination


def publish(home):
    aurora.receipt_path(home).write_text(json.dumps({'version': 1, 'scope': 'metrics-home-test'}))


def test_retained_store_reselects_and_never_reopens_source(homes, monkeypatch):
    home, store, destination = homes
    publish(home)
    before = activation.data_fence(store.database_path)
    connect = sqlite3.connect

    def guarded(path, *args, **kwargs):
        if str(path) == str(store.database_path):
            pytest.fail('retained store reopened retired source')
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', guarded)
    with store._connection() as connection:
        connection.execute("INSERT INTO consent_marks VALUES ('obs','2026-12-04T01:00:00Z')")
    assert store._primary.scope == 'metrics-home-test'
    aurora.receipt_path(home).unlink()
    with store._connection() as connection:
        assert connection.execute('SELECT stamp FROM consent_marks').fetchone()[0] == '2026-12-04T01:00:00Z'
    assert activation.data_fence(store.database_path) == before
    with connect(destination) as connection:
        assert connection.execute('SELECT count(*) FROM consent_marks').fetchone()[0] == 1


def test_existing_local_clock_requires_offline_migration(homes):
    _, store, _destination = homes
    store.database_path.write_bytes(b"retired-source")
    before = store.database_path.read_bytes()
    config = PrimaryConfig('http://127.0.0.1:1', 'token', 'metrics-home-test')
    with pytest.raises(ValueError, match="offline full-history"):
        activation.copy_empty_state(store.database_path, config)
    assert store.database_path.read_bytes() == before


def test_inflight_connection_blocks_handoff_and_waiter_reselects(homes):
    home, store, destination = homes
    entered, release, attempted = threading.Event(), threading.Event(), threading.Event()

    def writer():
        with store._connection() as connection:
            entered.set()
            assert release.wait(10)
            connection.execute("INSERT INTO consent_marks VALUES ('obs','2026-12-04T01:00:00Z')")

    def activate():
        attempted.set()
        with admission(home):
            with sqlite3.connect(destination) as connection:
                assert connection.execute('SELECT count(*) FROM consent_marks').fetchone()[0] == 1
            publish(home)

    with ThreadPoolExecutor(2) as pool:
        pending_writer = pool.submit(writer)
        assert entered.wait(10)
        pending_flip = pool.submit(activate)
        assert attempted.wait(10)
        assert aurora.receipt_path(home).exists()
        release.set()
        pending_writer.result(10)
        pending_flip.result(10)
    before = activation.data_fence(store.database_path)
    with store._connection() as connection:
        connection.execute("INSERT INTO consent_marks VALUES ('data','2026-12-04T01:00:20Z')")
    assert activation.data_fence(store.database_path) == before