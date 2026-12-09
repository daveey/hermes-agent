"""Canonical gateway lifecycle refusals retry only when no submission was attempted."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest

from cron import jobs, scheduler, scheduler_authority, unreachable_retry as retry
from cron.scheduler_bookkeeping import finish_completed_run
from hermes_cli.gateway_client import GatewayUnavailableError

pytestmark = pytest.mark.usefixtures("cron_sqlite")


@pytest.fixture
def clock(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    current = [datetime(2026, 12, 7, 20, 31, tzinfo=UTC)]
    monkeypatch.setattr(jobs, "_hermes_now", lambda: current[0])
    monkeypatch.setattr(retry, "_hermes_now", lambda: current[0])
    monkeypatch.setattr("hermes_cli.config.load_config", dict)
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


@pytest.mark.parametrize("source", ["script", "monitor_script", "monitor_url"])
def test_presubmit_refusal_retries_sources_without_running_them(clock, monkeypatch, source):
    refuse(monkeypatch, GatewayUnavailableError("Gateway draining", "draining"))
    snapshot = jobs.create_job("source job", "every 120m")
    # A dial refusal precedes owner admission, including any source evaluation.
    snapshot[source] = "https://example.com" if source == "monitor_url" else "collect.py"
    snapshot["_scheduled_instant"] = snapshot["next_run_at"]
    stored = settle(snapshot, "source-fire")
    assert stored[retry.STATE_KEY]["cause"] == "gateway_lifecycle"


def test_extra_fire_with_scheduled_marker_is_not_flagged(clock):
    snapshot = jobs.create_job("manual job", "every 120m")
    snapshot.update(_scheduled_instant=snapshot["next_run_at"],
                    fire_claim={"extra_slot": snapshot["next_run_at"]})
    assert not retry.flag_gateway_lifecycle_failure(
        snapshot, GatewayUnavailableError("Gateway starting", "starting"))
    assert not snapshot.get("_gateway_lifecycle")


@pytest.mark.parametrize("gate", ["once", "paused", "disabled", "final_repeat"])
def test_inapplicable_lifecycle_failure_does_not_rearm(clock, monkeypatch, gate):
    refuse(monkeypatch, GatewayUnavailableError("Gateway draining", "draining"))
    schedule = (clock[0] + timedelta(minutes=1)).isoformat() if gate == "once" else "every 120m"
    snapshot = jobs.create_job("gated job", schedule, repeat=1 if gate == "final_repeat" else None)
    if gate == "paused":
        snapshot = jobs.pause_job(snapshot["id"], reason="operator pause")
    if gate == "disabled":
        # Retain the production config semantics, rather than changing existing causes.
        enabled = retry.retry_enabled
        monkeypatch.setattr(retry, "retry_enabled", lambda: enabled({"cron": {"retry_unreachable": False}}))
    snapshot["_scheduled_instant"] = snapshot["next_run_at"]
    snapshot["_gateway_lifecycle"] = True
    assert not retry.will_retry(snapshot)
    stored = settle(snapshot, "gated-fire")
    assert retry.STATE_KEY not in stored
    if gate == "paused":
        assert stored["state"] == "paused" and not stored["enabled"]
        assert stored["paused_reason"] == "operator pause"
    if gate in {"once", "final_repeat"}:
        assert stored["state"] == "completed" and not stored["enabled"]


def test_existing_journal_keeps_dial_refusal_unknown(clock, monkeypatch):
    from utils import atomic_json_write

    refuse(monkeypatch, GatewayUnavailableError("Gateway starting", "starting"))
    snapshot = jobs.create_job("recover job", "every 120m")
    snapshot["_scheduled_instant"] = snapshot["next_run_at"]
    journal = scheduler_authority.journal_path(snapshot["id"], "prepared-fire")
    journal.parent.mkdir(parents=True, exist_ok=True)
    atomic_json_write(journal, {"params": {"job_id": snapshot["id"],
                      "request_id": "prepared-fire", "extra_prompt": None}, "receipt": None})
    before = journal.read_bytes()
    with pytest.raises(scheduler_authority.CronExecutionUnknown):
        scheduler_authority.run_canonical_job(snapshot, execution_id="prepared-fire")
    assert not snapshot.get("_gateway_lifecycle")
    assert journal.read_bytes() == before


@pytest.mark.parametrize("causes", [
    ("gateway_lifecycle", "model_unreachable", "gateway_lifecycle", "gateway_lifecycle"),
    ("model_unreachable", "gateway_lifecycle", "storage_busy"),
])
def test_mixed_causes_share_attempt_cap(clock, causes):
    snapshot = jobs.create_job("mixed outage", "every 120m")
    for attempt, cause in enumerate(causes, 1):
        snapshot["_scheduled_instant"] = snapshot["next_run_at"]
        assert jobs.mark_job_run(snapshot["id"], False, cause, **{cause: True},
                                 ladder_rung=retry.is_retry_run(snapshot))
        snapshot = jobs.get_job(snapshot["id"])
        if attempt == len(causes):
            assert retry.STATE_KEY not in snapshot
        else:
            assert snapshot[retry.STATE_KEY]["attempt"] == attempt
            assert snapshot[retry.STATE_KEY]["cause"] == cause
            clock[0] = datetime.fromisoformat(snapshot["next_run_at"])
    assert snapshot["repeat"]["completed"] == 1


@pytest.mark.parametrize("case, suppressed", [
    ("pending", True), ("exhausted", False), ("natural_sooner", False),
    ("paused", False), ("disabled", False), ("final_repeat", False),
])
def test_notice_suppression_matches_actual_lifecycle_plan(clock, monkeypatch, case, suppressed):
    from contextlib import nullcontext

    snapshot = jobs.create_job("notice job", "every 1m" if case == "natural_sooner" else "every 120m",
                               repeat=1 if case == "final_repeat" else None)
    if case == "paused":
        snapshot = jobs.pause_job(snapshot["id"])
    if case == "disabled":
        monkeypatch.setattr(retry, "retry_enabled", lambda: False)
    if case == "exhausted":
        snapshot[retry.STATE_KEY] = {"attempt": 3, "cause": "gateway_lifecycle"}
    snapshot.update(_scheduled_instant=snapshot["next_run_at"], _gateway_lifecycle=True)
    monkeypatch.setattr(scheduler, "save_job_output", lambda *_a: None)
    monkeypatch.setattr(scheduler, "_compose_run_delivery", lambda *_a, **_kw:
                        ("Gateway draining", False, False, False, None))
    monkeypatch.setattr(scheduler, "_origin_unresolved", lambda *_a, **_kw: False)
    delivered = []
    monkeypatch.setattr(scheduler, "_deliver_result", lambda *_a, **_kw: delivered.append(True))

    class Fence:
        def side_effect_fence(self):
            return nullcontext(True)

        def lost(self):
            return False

    delivery = scheduler._RunDelivery(snapshot, False, "Gateway draining")
    scheduler._save_compose_deliver(delivery, Fence(), "", "failure output", adapters=None,
                                    loop=None, verbose=False, execution_token=None)
    assert delivery.should_deliver is not suppressed
    assert bool(delivered) is not suppressed


def test_claimed_lifecycle_rungs_survive_due_scan_and_count_once(clock, monkeypatch):
    refuse(monkeypatch, GatewayUnavailableError("Gateway draining", "draining"))
    dispatched = []
    monkeypatch.setattr(scheduler, "run_one_job", lambda job, **_kw: dispatched.append(job) or True)
    job_id = jobs.create_job("finite job", "every 120m", repeat=2)["id"]
    for attempt in range(4):
        stored = jobs.get_job(job_id)
        assert stored is not None
        clock[0] = datetime.fromisoformat(stored["next_run_at"])
        due = next(job for job in jobs.get_due_jobs() if job["id"] == job_id)
        execution_id = f"claimed-{attempt}"
        assert scheduler._process_due_job(dict(due, execution_id=execution_id), None, None, False)
        snapshot = dispatched[-1]
        success, _output, _answer, error = scheduler_authority.run_canonical_job(
            snapshot, execution_id=execution_id)
        assert not success
        assert retry.will_retry(snapshot) is (attempt < 3)
        assert finish_completed_run(scheduler._RunDelivery(snapshot, success, error),
                                    snapshot["fire_claim"]["by"], execution_id)
        stored = jobs.get_job(job_id)
        assert stored is not None
        assert stored["repeat"]["completed"] == 1
        assert stored["enabled"] and stored["state"] == "scheduled"
        assert not scheduler_authority.journal_path(job_id, execution_id).exists()
        if attempt < 3:
            assert stored[retry.STATE_KEY]["attempt"] == attempt + 1
        else:
            assert retry.STATE_KEY not in stored


def test_stale_owner_cannot_schedule_retry(clock):
    snapshot = jobs.create_job("repo manager", "every 120m")
    before = jobs.get_job(snapshot["id"])
    assert not jobs.mark_job_run(snapshot["id"], False, "draining", gateway_lifecycle=True,
                                 expected_fire_owner="stale-owner")
    assert jobs.get_job(snapshot["id"]) == before
