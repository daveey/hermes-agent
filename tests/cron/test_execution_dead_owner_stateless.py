"""Dead-owner probes must not retain HTTP transactions or clobber new progress."""
import pytest

from cron import executions
from cron.storage.connection import Connection
from tests.fixtures import cron_primary

remote_queue = cron_primary.remote_queue


@pytest.fixture
def remote_execution(remote_queue, monkeypatch):
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", None)
    monkeypatch.setattr(executions, "_emit_execution_state", lambda *a, **k: None)
    record = executions.create_execution("job", source="manual")
    monkeypatch.setattr(executions, "_PROCESS_ID", "other-process")
    return record, remote_queue[1]


def test_dead_owner_uses_stateless_probe_and_atomic_mutation(remote_execution, monkeypatch):
    record, requests = remote_execution
    monkeypatch.setattr(executions, "_owner_is_live", lambda *a: False)
    requests.clear()
    assert executions.terminalize_dead_owner(record["id"], reason="worker exited")
    assert [path for _, path, _ in requests] == ["/exec", "/exec"]
    result = executions.get_execution(record["id"])
    assert result["status"] == "unknown"
    assert result["error"] == "worker exited"
    assert not executions.terminalize_dead_owner(record["id"], reason="again")


def test_progress_after_probe_prevents_terminalization(remote_execution, monkeypatch):
    record, requests = remote_execution
    original_post = Connection._post
    injected = False

    def post(client, path, payload, **kwargs):
        nonlocal injected
        if path == "/exec" and not payload.get("read_only") and not injected:
            injected = True
            original_post(client, "/exec", {"statements": [{
                "sql": "UPDATE executions SET progress_at=? WHERE id=?",
                "params": ["new-owner-progress", record["id"]],
            }]})
        return original_post(client, path, payload, **kwargs)

    monkeypatch.setattr(executions, "_owner_is_live", lambda *a: False)
    monkeypatch.setattr(Connection, "_post", post)
    requests.clear()
    assert not executions.terminalize_dead_owner(record["id"], reason="worker exited")
    assert injected
    result = executions.get_execution(record["id"])
    assert result["status"] == "claimed"
    assert result["progress_at"] == "new-owner-progress"
    assert not any("/tx/" in path for _, path, _ in requests)
