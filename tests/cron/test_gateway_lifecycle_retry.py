"""Canonical gateway lifecycle refusals retry only when no submission was attempted."""
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest

from cron import jobs, scheduler, scheduler_authority, unreachable_retry as retry
from cron.scheduler_bookkeeping import finish_completed_run
from hermes_cli.gateway_client import GatewayUnavailableError


@pytest.fixture
def clock(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    current = [datetime(2026, 12, 7, 20, 31, tzinfo=UTC)]
    monkeypatch.setattr(jobs, "_hermes_now", lambda: current[0])
    monkeypatch.setattr(retry, "_hermes_now", lambda: current[0])
    monkeypatch.setattr(retry, "retry_enabled", lambda: True)
    monkeypatch.setattr("gateway.session_cron.owner_for_home", lambda _home: None)
    monkeypatch.setattr(scheduler, "finish_execution", lambda *_a, **_kw: None)
    return current


def refuse(monkeypatch, error):
    @asynccontextmanager
    async def connect():
        raise error
        yield  # pragma: no cover

    monkeypatch.setattr("hermes_cli.gateway_client.connect_gateway", connect)


def settle(job, execution_id):
    success, _output, _answer, error = scheduler_authority.run_canonical_job(
        job, execution_id=execution_id)
    assert not success
    assert finish_completed_run(scheduler._RunDelivery(job, success, error), None, execution_id)
    return jobs.get_job(job["id"])


@pytest.mark.parametrize("state", ["draining", "starting"])
def test_lifecycle_retry_survives_reload_and_exhausts(clock, monkeypatch, state):
    refuse(monkeypatch, GatewayUnavailableError("Gateway lifecycle refusal", state, "not_ready"))
    job_id = jobs.create_job("repo manager", "every 120m", repeat=10)["id"]
    for attempt, delay in enumerate((120, 240, 300), 1):
        snapshot = jobs.get_job(job_id)
        snapshot["_scheduled_instant"] = snapshot["next_run_at"]
        stored = settle(snapshot, f"fire-{attempt}")
        assert stored[retry.STATE_KEY]["attempt"] == attempt
        assert stored[retry.STATE_KEY]["cause"] == "gateway_lifecycle"
        assert stored["next_run_at"] == (clock[0] + timedelta(seconds=delay)).isoformat()
        assert stored["repeat"]["completed"] == 1
        # Reopen the durable store on every rung: no process-local retry counter.
        assert next(j for j in jobs.load_jobs() if j["id"] == job_id)[retry.STATE_KEY] == stored[retry.STATE_KEY]
        clock[0] += timedelta(seconds=delay)
        assert job_id in {j["id"] for j in jobs.get_due_jobs()}

    snapshot = jobs.get_job(job_id)
    snapshot["_scheduled_instant"] = snapshot["next_run_at"]
    stored = settle(snapshot, "fire-exhausted")
    assert retry.STATE_KEY not in stored
    assert stored["next_run_at"] == (clock[0] + timedelta(minutes=120)).isoformat()
    assert stored["repeat"]["completed"] == 1


@pytest.mark.parametrize("success", [True, False])
def test_success_or_nontransient_failure_resets_retry(clock, monkeypatch, success):
    refuse(monkeypatch, GatewayUnavailableError("Gateway starting", "starting", "deadline"))
    snapshot = jobs.create_job("repo manager", "every 120m")
    snapshot["_scheduled_instant"] = snapshot["next_run_at"]
    stored = settle(snapshot, "initial-fire")
    assert retry.STATE_KEY in stored
    assert jobs.mark_job_run(snapshot["id"], success, None if success else "ordinary failure", ladder_rung=True)
    stored = jobs.get_job(snapshot["id"])
    assert retry.STATE_KEY not in stored
    assert stored["last_status"] == ("ok" if success else "error")
    assert stored["next_run_at"] == (clock[0] + timedelta(minutes=120)).isoformat()


@pytest.mark.parametrize("schedule", ["every 1m", "every 2m"])
def test_retry_never_delays_natural_interval(clock, monkeypatch, schedule):
    refuse(monkeypatch, GatewayUnavailableError("Gateway draining", "draining"))
    snapshot = jobs.create_job("fast job", schedule)
    snapshot["_scheduled_instant"] = snapshot["next_run_at"]
    stored = settle(snapshot, "fast-fire")
    assert retry.STATE_KEY not in stored
    assert datetime.fromisoformat(stored["next_run_at"]) <= clock[0] + timedelta(minutes=2)


@pytest.mark.parametrize("error", [
    RuntimeError("GatewayUnavailableError: Gateway draining: not_ready"),
    GatewayUnavailableError("Gateway unavailable", "stopped"),
])
def test_nonlifecycle_errors_use_normal_schedule(clock, monkeypatch, error):
    refuse(monkeypatch, error)
    snapshot = jobs.create_job("repo manager", "every 120m")
    snapshot["_scheduled_instant"] = snapshot["next_run_at"]
    stored = settle(snapshot, "normal-error")
    assert retry.STATE_KEY not in stored
    assert stored["next_run_at"] == (clock[0] + timedelta(minutes=120)).isoformat()


def test_postsubmit_lifecycle_error_remains_unknown(clock, monkeypatch):
    class Client:
        async def rpc(self, _method, **_params):
            raise GatewayUnavailableError("Gateway draining", "draining")

    @asynccontextmanager
    async def connect():
        yield Client()

    monkeypatch.setattr("hermes_cli.gateway_client.connect_gateway", connect)
    snapshot = jobs.create_job("repo manager", "every 120m")
    snapshot["_scheduled_instant"] = snapshot["next_run_at"]
    with pytest.raises(scheduler_authority.CronExecutionUnknown):
        scheduler_authority.run_canonical_job(snapshot, execution_id="uncertain-fire")
    assert not snapshot.get("_gateway_lifecycle")
    assert retry.STATE_KEY not in jobs.get_job(snapshot["id"])


def test_manual_run_and_onefire_override_are_not_retried(clock, monkeypatch):
    refuse(monkeypatch, GatewayUnavailableError("Gateway draining", "draining"))
    snapshot = jobs.create_job("repo manager", "every 120m")
    assert not retry.flag_gateway_lifecycle_failure(snapshot, GatewayUnavailableError("draining", "draining"))
    snapshot.update(_scheduled_instant=snapshot["next_run_at"], manual_run_prompt="one fire only")
    stored = settle(snapshot, "override-fire")
    assert retry.STATE_KEY not in stored


def test_stale_owner_cannot_schedule_retry(clock):
    snapshot = jobs.create_job("repo manager", "every 120m")
    before = jobs.get_job(snapshot["id"])
    assert not jobs.mark_job_run(snapshot["id"], False, "draining", gateway_lifecycle=True,
                                 expected_fire_owner="stale-owner")
    assert jobs.get_job(snapshot["id"]) == before
