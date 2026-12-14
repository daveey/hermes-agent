"""Lost submit replies are observed on later ticks, never re-submitted."""
import asyncio
from contextlib import asynccontextmanager
import json

import pytest

from cron import executions, jobs, scheduler, scheduler_authority, scheduler_tick
from hermes_cli import gateway_client

pytestmark = pytest.mark.usefixtures('cron_sqlite')


@pytest.mark.parametrize('outcome', ['terminal', 'missing'])
@pytest.mark.parametrize('resume_fails_once', [False, True])
def test_submit_timeout_is_reconciled_on_subsequent_tick(tmp_path, monkeypatch, outcome, resume_fails_once):
    calls = []
    state = {'status': 'started'}

    class Peer:
        async def rpc(self, method, **params):
            calls.append(method)
            if method == 'cron.submit':
                raise gateway_client.GatewayRPCTimeoutError('Gateway RPC cron.submit timed out after 30s')
            assert method == 'cron.recover'
            return state

    @asynccontextmanager
    async def connected():
        yield Peer()

    monkeypatch.setattr(gateway_client, 'connect_gateway', connected)
    monkeypatch.setattr(scheduler, 'run_job', lambda job, **kw: scheduler_authority.run_canonical_job(job))
    monkeypatch.setattr(scheduler, '_maybe_reap_dead_owners', lambda: None)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        fire = executions.create_execution(job['id'], source='test')['id']
        assert scheduler._run_one_job_body(dict(job, execution_id=fire)) is False
        journal = scheduler_authority.journal_path(job['id'], fire)
        assert journal.exists()
        assert jobs.get_job(job['id'])['state'] == 'paused'
        assert executions.get_execution(fire)['status'] == 'unknown'
        scheduler_tick._pre_dispatch_housekeeping(scheduler, headless=False)
        assert journal.exists()  # still running: no overlapping fire
        assert jobs.get_job(job['id'])['state'] == 'paused'
        state.update(status=outcome, job=job, result=[True, 'document', 'answer', None])
        if resume_fails_once:
            lift = scheduler_authority._lift_pause
            def interrupted_resume(*args):
                raise OSError('resume storage temporarily unavailable')
            monkeypatch.setattr(scheduler_authority, '_lift_pause', interrupted_resume)
            scheduler_tick._pre_dispatch_housekeeping(scheduler, headless=False)
            assert journal.exists()  # settlement must not discard the pause recovery link
            assert jobs.get_job(job['id'])['state'] == 'paused'
            monkeypatch.setattr(scheduler_authority, '_lift_pause', lift)
        scheduler_tick._pre_dispatch_housekeeping(scheduler, headless=False)
        saved = jobs.get_job(job['id'])
        assert (saved['state'], saved['enabled'], saved['paused_reason']) == ('scheduled', True, None)
        assert executions.get_execution(fire)['status'] == ('completed' if outcome == 'terminal' else 'failed')
        assert not journal.exists()
        assert calls.count('cron.submit') == 1


def test_settled_ledger_still_lifts_exact_pause_after_recovery_crash(tmp_path, monkeypatch):
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        fire = executions.create_execution(job['id'], source='test')['id']
        journal = scheduler_authority.journal_path(job['id'], fire)
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text(json.dumps({'params': {'job_id': job['id'], 'request_id': fire,
                                                 'extra_prompt': None}, 'receipt': None}))
        scheduler_authority.pause_for_unknown(job['id'], fire, 'unverified admission')
        executions.finish_execution(fire, success=True)
        scheduler_authority.reconcile_pending(allow_connect=False)
        assert jobs.get_job(job['id'])['enabled'] is True
        assert not journal.exists()


def test_twelve_submits_are_serialized_but_status_is_not(monkeypatch):
    import threading
    active = peak = polled = 0
    guard = threading.Lock()
    done = threading.Event()

    class Peer:
        async def rpc(self, method, **params):
            nonlocal active, peak, polled
            if method == 'cron.submit':
                with guard:
                    active += 1
                    peak = max(peak, active)
                await asyncio.sleep(.01)  # health: allow HX013 -- simulated admission latency measures overlap in the submit gate
                with guard:
                    active -= 1
                return {'session_id': params['job_id'], 'admission_id': params['request_id']}
            assert method == 'cron.status'
            with guard:
                polled += 1
                if polled == 12:
                    done.set()
            assert await asyncio.to_thread(done.wait, 10)
            return {'status': 'terminal', 'result': [True, 'output', 'answer', None]}

    @asynccontextmanager
    async def connected():
        yield Peer()

    monkeypatch.setattr(gateway_client, 'connect_gateway', connected)

    async def burst():
        results = await asyncio.gather(*(asyncio.to_thread(
            scheduler_authority.run_canonical_job, {'id': f'job-{i}'}, execution_id=f'fire-{i}')
            for i in range(12)))
        assert all(result[0] for result in results)

    asyncio.run(burst())
    assert peak == 1
    assert polled == 12