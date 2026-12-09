"""Retired paths never open an engine, including explicit non-live paths."""
import sqlite3
import pytest

from gateway import hosted_rooms
from hermes_cli import projects_db
from hermes_cli.observability import shared_metrics, shared_metrics_group_chats
from hermes_cli.observability.metrics_store import activate_empty
from persistence.core.errors import StoreUnavailable


@pytest.fixture(autouse=True)
def forbid_engine(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("retired local engine access")
    monkeypatch.setattr(sqlite3, "connect", forbidden)


@pytest.mark.parametrize("explicit", [False, True])
def test_projects_without_primary_refuse_without_touching_source(tmp_path, monkeypatch, explicit):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    path = tmp_path / ("fixture.db" if explicit else "projects.db")
    path.write_bytes(b"retired-source")
    with pytest.raises(StoreUnavailable, match="retired"):
        projects_db.connect(path if explicit else None)
    assert path.read_bytes() == b"retired-source"


@pytest.mark.parametrize("explicit", [False, True])
def test_metrics_without_activation_refuse_without_touching_source(tmp_path, monkeypatch, explicit):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path = tmp_path / "telemetry/shared_metrics/metrics.sqlite3"
    if explicit:
        path = tmp_path / "fixture.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"retired-metrics")
    with pytest.raises(StoreUnavailable, match="retired"):
        shared_metrics.SharedMetricsStore(path if explicit else None)
    assert path.read_bytes() == b"retired-metrics"


def test_online_metrics_activation_refuses_existing_local_bytes(tmp_path):
    path = tmp_path / "metrics.db"
    path.write_bytes(b"retired-history")
    with pytest.raises(ValueError, match="offline full-history"):
        activate_empty.empty_snapshot(path)
    assert path.read_bytes() == b"retired-history"
    assert activate_empty.empty_snapshot(tmp_path / "absent.db") == {"telemetry_state": [], "consent_marks": []}


def test_hosted_path_operations_refuse_without_creating_a_store(tmp_path):
    path = tmp_path / "shared-state.db"
    with pytest.raises(StoreUnavailable, match="retired"):
        hosted_rooms.peer_room_is_reserved(path, room_id="room", target_profile="default")
    with pytest.raises(StoreUnavailable, match="retired"):
        hosted_rooms.list_remote_run_receipts(path)
    with pytest.raises(StoreUnavailable, match="retired"):
        hosted_rooms.claim_authority(path, room_id="room", expected_gateway_id="old", expected_epoch=1,
                                    new_gateway_id="new", event_id="claim")
    assert not path.exists()


def test_unimplemented_group_chat_aggregate_omits_counts_instead_of_false_zero():
    assert shared_metrics_group_chats.group_chat_snapshot_fields() == {}
