"""Incident lifecycle mutations use single scope-locked stateless requests."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from cron import incidents
from tests.fixtures import cron_primary

remote_queue = cron_primary.remote_queue


@pytest.fixture
def remote_incidents(remote_queue, monkeypatch):
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", None)
    return remote_queue


def test_lifecycle_and_terminal_ack(remote_incidents):
    _, requests = remote_incidents
    incident_id, new = incidents.upsert_incident("job", "boom", output_file="first")
    assert new
    assert [path for _, path, _ in requests] == ["/exec"]
    requests.clear()
    assert incidents.upsert_incident("job", "boom", output_file="second") == (incident_id, False)
    assert [path for _, path, _ in requests] == ["/exec"]
    assert incidents.get_incident(incident_id)["output_file"] == "second"
    assert incidents.set_incident_state(incident_id, "detected") is False
    assert incidents.set_incident_state(incident_id, "alerted")
    assert incidents.set_incident_state(incident_id, "alerted")
    assert incidents.close_incidents_for_recovered_job("job") == 1
    assert incidents.upsert_incident("job", "boom") == (incident_id, True)
    row = incidents.get_incident(incident_id)
    assert row["state"] == "detected"
    assert row["alerted_at"] is None and row["closed_at"] is None
    assert incidents.ack_incident(incident_id)
    closed = incidents.get_incident(incident_id)
    assert closed["acked_at"] == closed["closed_at"]
    assert incidents.upsert_incident("job", "boom") == (incident_id, False)
    for state in incidents.INCIDENT_STATES:
        requests.clear()
        assert incidents.set_incident_state(incident_id, state) is False
        assert [path for _, path, _ in requests] == ["/exec"]
    assert incidents.get_incident(incident_id)["state"] == "closed"
    assert incidents.set_incident_state("missing", "closed") is False
    requests.clear()
    assert incidents.set_incident_state(incident_id, "invalid") is False
    assert requests == []


def test_concurrent_same_signature_is_new_once(remote_incidents):
    _, requests = remote_incidents
    assert incidents.list_incidents() == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: incidents.upsert_incident("job", "boom"), range(2)))
    assert sorted(new for _, new in outcomes) == [False, True]
    assert len({key for key, _ in outcomes}) == 1
    assert len(incidents.list_incidents()) == 1
    assert not any("/tx/" in path for _, path, _ in requests)
