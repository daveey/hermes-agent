"""Empty-store activation cannot silently discard identity, consent or pending metrics."""
import os
import sqlite3
from dataclasses import replace

import pytest

from cron.storage.config import PrimaryConfig
from hermes_cli.observability import shared_metrics
from tests._fixtures.shared_metrics_store import SharedMetricsStore
from hermes_cli.observability.metrics_store import activate_empty as activation
from hermes_cli.observability.metrics_store.aurora import receipt_path


@pytest.fixture
def empty_home(tmp_path, monkeypatch):
    monkeypatch.setattr(shared_metrics, 'get_hermes_home', lambda: tmp_path)
    monkeypatch.setattr(shared_metrics, 'live_config', lambda path, **kwargs: None)
    store = SharedMetricsStore()
    monkeypatch.setattr(activation, 'get_hermes_home', lambda: tmp_path)
    monkeypatch.setattr(activation, 'read_raw_config_readonly', lambda: {'telemetry': {'shared_metrics': {'enabled': False, 'send': False}}})
    monkeypatch.setattr(activation, 'primary_config', lambda home: PrimaryConfig('http://127.0.0.1:1', 'token', 'home-test'))
    return tmp_path, store


def test_empty_snapshot_is_readonly_and_rejects_identity(empty_home):
    home, store = empty_home
    before = activation.data_fence(store.database_path)
    with pytest.raises(ValueError, match="offline full-history"):
        activation.empty_snapshot(store.database_path)
    assert activation.data_fence(store.database_path) == before
    with sqlite3.connect(store.database_path) as connection:
        connection.execute("INSERT INTO telemetry_state VALUES ('install_id','private')")
    with pytest.raises(ValueError, match='offline full-history'):
        activation.empty_snapshot(store.database_path)
    assert not receipt_path(home).exists()


def test_nonempty_history_refused(empty_home):
    home, store = empty_home
    with sqlite3.connect(store.database_path) as connection:
        connection.execute("INSERT INTO send_consent_windows VALUES ('a','b',NULL)")
    with pytest.raises(ValueError, match='full-history'):
        activation.empty_snapshot(store.database_path)
    assert not receipt_path(home).exists()


def test_quiet_fence_and_post_activation_catchup(empty_home, monkeypatch):
    home, _store = empty_home
    calls = []
    monkeypatch.setattr(activation, 'copy_empty_state', lambda path, config: calls.append((receipt_path(home).exists(), config.scope)))
    monkeypatch.setattr(activation.time, 'sleep', lambda seconds: None)
    result = activation.activate(quiet_seconds=1)
    assert calls == [(False, 'metrics-home-test'), (True, 'metrics-home-test')]
    assert result['history'] == 'verified-empty-opted-out'
    assert receipt_path(home).stat().st_mode & 0o777 == 0o600


def test_fence_movement_never_activates(empty_home, monkeypatch):
    home, store = empty_home
    monkeypatch.setattr(activation, 'copy_empty_state', lambda path, config: None)
    def move_source_fence(seconds):
        before = store.database_path.stat()
        # touch() can share the original mtime on a fast/coarse-clock filesystem.
        os.utime(store.database_path, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
        assert store.database_path.stat().st_mtime_ns != before.st_mtime_ns

    monkeypatch.setattr(activation.time, 'sleep', move_source_fence)
    with pytest.raises(RuntimeError, match='source changed'):
        activation.activate(quiet_seconds=1)
    assert not receipt_path(home).exists()


def test_catchup_failure_keeps_primary_sticky(empty_home, monkeypatch):
    home, _store = empty_home

    def copy(path, config):
        if receipt_path(home).exists():
            raise sqlite3.OperationalError('catchup unavailable')

    monkeypatch.setattr(activation, 'copy_empty_state', copy)
    monkeypatch.setattr(activation.time, 'sleep', lambda seconds: None)
    with pytest.raises(sqlite3.OperationalError):
        activation.activate(quiet_seconds=1)
    assert receipt_path(home).exists()


def test_active_collection_is_not_empty_store_permission(empty_home, monkeypatch):
    home, _ = empty_home
    monkeypatch.setattr(activation, 'read_raw_config_readonly', lambda: {'telemetry': {'shared_metrics': {'enabled': True, 'send': False}}})
    with pytest.raises(ValueError, match='explicit'):
        activation.activate(quiet_seconds=1)
    assert not receipt_path(home).exists()