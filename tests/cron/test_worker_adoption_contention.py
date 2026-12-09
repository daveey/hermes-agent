"""Remote adoption errors are not replayable: the CAS may already have committed."""
import json
from unittest.mock import Mock

import pytest

from cron import executions, scheduler, scheduler_adoption
from persistence.core.errors import StoreUnavailable


@pytest.fixture
def worker_payload(tmp_path, monkeypatch):
    payload, ack = tmp_path / "payload.json", tmp_path / "ready.json"
    payload.write_text(json.dumps({
        "job": {"id": "job", "execution_id": "exec"}, "profile_home": str(tmp_path)}))
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
    monkeypatch.setattr(scheduler, "adopt_worker_fire_claim", lambda *args: True)
    monkeypatch.setattr(scheduler, "run_one_job", Mock(return_value=True))
    return payload, ack


@pytest.mark.parametrize("outcome", [None, {"status": "running"}])
def test_adoption_preserves_cas_result(outcome, worker_payload, monkeypatch):
    adopt = Mock(return_value=outcome)
    monkeypatch.setattr(executions, "adopt_claimed_execution", adopt)
    payload, ack = worker_payload
    assert scheduler._run_external_worker_payload(payload, ack) is (outcome is not None)
    assert ack.exists() is (outcome is not None)
    adopt.assert_called_once_with("exec")


def test_uncertain_adoption_failure_is_not_replayed(worker_payload, monkeypatch):
    error = StoreUnavailable("lost reply after remote CAS")
    adopt = Mock(side_effect=error)
    monkeypatch.setattr(executions, "adopt_claimed_execution", adopt)
    payload, ack = worker_payload
    with pytest.raises(StoreUnavailable) as caught:
        scheduler._run_external_worker_payload(payload, ack)
    assert caught.value is error
    assert not ack.exists()
    scheduler.run_one_job.assert_not_called()
    adopt.assert_called_once_with("exec")


def test_dead_worker_without_adoption_still_reports_dispatch_failure():
    with pytest.raises(scheduler_adoption.WorkerNeverAdoptedError, match="before ownership acknowledgement"):
        scheduler_adoption.raise_if_never_adopted(
            {"status": "claimed", "handoff_pending": True}, 1, ": remote unavailable")
    scheduler_adoption.raise_if_never_adopted({"status": "running"}, 1, "")
