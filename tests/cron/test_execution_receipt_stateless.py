"""Receipt recovery must not retain HTTP transactions or overwrite a new owner."""
import pytest

from cron import executions
from cron.storage.connection import Connection
from tests.fixtures import cron_primary

remote_queue = cron_primary.remote_queue


@pytest.fixture
def remote_execution(remote_queue, monkeypatch):
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", None)
    monkeypatch.setattr(executions, "_emit_execution_state", lambda *a, **k: None)
    monkeypatch.setattr(executions, "record_cron_finish", lambda *a, **k: None)
    record = executions.create_execution("job", source="manual")
    monkeypatch.setattr(executions, "_PROCESS_ID", "other-process")
    monkeypatch.setattr(executions, "_owner_is_live", lambda *a: False)
    return record, remote_queue[1]


@pytest.mark.parametrize("success", [True, False])
def test_receipt_uses_stateless_probe_and_atomic_mutation(remote_execution, success):
    record, requests = remote_execution
    requests.clear()
    result = executions.recover_receipted_execution(
        record["id"], "job", success=success, error="failed", delivery_outcome="sent")
    assert result is not None
    assert result["status"] == ("completed" if success else "failed")
    assert result["delivery_outcome"] == "sent"
    assert [path for _, path, _ in requests] == ["/exec", "/exec"]
    assert executions.recover_receipted_execution(record["id"], "job", success=True) is None
    stored = executions.get_execution(record["id"])
    assert stored is not None
    assert stored["status"] == result["status"]


@pytest.mark.parametrize("assignment,params", [
    ("progress_at=?", ["new-progress"]),
    ("process_id=?, process_started_at=?", ["adopted-owner", "new-start"]),
    ("status=?", ["completed"]),
])
def test_intervening_change_refuses_receipt(remote_execution, monkeypatch, assignment, params):
    record, requests = remote_execution
    original_post = Connection._post
    injected = False

    def post(client, path, payload, **kwargs):
        nonlocal injected
        if path == "/exec" and not payload.get("read_only") and not injected:
            injected = True
            original_post(client, "/exec", {"statements": [{
                "sql": f"UPDATE executions SET {assignment} WHERE id=?",
                "params": [*params, record["id"]],
            }]})
        return original_post(client, path, payload, **kwargs)

    monkeypatch.setattr(Connection, "_post", post)
    requests.clear()
    assert executions.recover_receipted_execution(record["id"], "job", success=False) is None
    assert injected
    result = executions.get_execution(record["id"])
    assert result is not None
    assert result["error"] is None
    for column, value in zip(assignment.replace("=?", "").split(", "), params):
        assert result[column] == value
    assert not any("/tx/" in path for _, path, _ in requests)


def test_same_process_unknown_receipt_can_settle(remote_execution, monkeypatch):
    record, requests = remote_execution
    monkeypatch.setattr(executions, "_PROCESS_ID", record["process_id"])
    assert executions.give_up_execution(record["id"], reason="unknown outcome")
    requests.clear()
    result = executions.recover_receipted_execution(record["id"], "job", success=True)
    assert result is not None
    assert result["status"] == "completed"
    assert result["error"] is None
    assert [path for _, path, _ in requests] == ["/exec", "/exec"]


def test_live_owner_or_wrong_job_cannot_settle(remote_execution, monkeypatch):
    record, requests = remote_execution
    monkeypatch.setattr(executions, "_owner_is_live", lambda *a: True)
    requests.clear()
    assert executions.recover_receipted_execution(record["id"], "job", success=True) is None
    assert executions.recover_receipted_execution(record["id"], "wrong-job", success=True) is None
    assert all(payload["read_only"] for _, _, payload in requests)
