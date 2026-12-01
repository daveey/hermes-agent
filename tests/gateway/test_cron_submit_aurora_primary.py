"""Agent cron ``submit`` under HERMES_AURORA_PRIMARY=1 (hub incident t_01a22d3d751af552).

Every hub agent cron failed with ``runtime_coordination_required`` once Aurora became the primary
store: ``commit_local_session`` ran its write callback on SessionDB's null connection
(``in_transaction`` always False), so ``store_receipt`` refused, and every receipt reader saw an
empty state_meta. Under primary the local-session receipt lives in the SessionDB's state_meta store
(``get_meta``/``set_meta``) and its sessions row and route in the control plane.
"""
import asyncio
import json
from types import SimpleNamespace

import httpx

from cron import jobs
from gateway import run, session_cron
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway.session_authority import SessionAuthority
from hermes_cli import aurora_sessions
from hermes_state import SessionDB
from hermes_state_local import POLICY_PREFIX, local_receipt
from hermes_state_runtime import begin_runtime_epoch
from tests.hermes_cli.test_aurora_sessions import _FakeControlPlane


class _SeqControlPlane(_FakeControlPlane):
    """The fake CP with the admission row the real control plane serializes
    (``routes/runtime.py::_serialize_admission``: ``request_id``, ``outcome``, ``seq`` and
    timestamps) and its exact ``(principal, session, request_id)`` replay."""

    def handler(self, request):
        path = request.url.path
        if request.method == 'POST' and path.startswith('/v1/sessions/') and path.endswith('/admissions'):
            body = json.loads(request.content or b'{}')
            sid = path[len('/v1/sessions/'):-len('/admissions')]
            for admission in self.admissions.values():
                if (body.get('request_id') and admission['session_id'] == sid
                        and admission.get('request_id') == body['request_id']
                        and admission.get('principal_id') == body.get('principal_id')):
                    return httpx.Response(201, json={'admission': admission, 'replayed': True})
            before = set(self.admissions)
            response = super().handler(request)
            for admission_id in set(self.admissions) - before:
                admission = self.admissions[admission_id]
                admission.update(request_id=body.get('request_id'), outcome=None, seq=len(self.admissions),
                                 created_at='2026-11-30T08:00:00+00:00', updated_at='2026-11-30T08:00:00+00:00')
                return httpx.Response(201, json={'admission': admission, 'replayed': False})
            return response
        return super().handler(request)


def _submit(authority, job_id, request_id):
    return asyncio.run(session_cron.operation(
        authority, 'submit', {'job_id': job_id, 'request_id': request_id, 'extra_prompt': None}))


def test_cron_submit_under_aurora_primary_commits_receipt(tmp_path, monkeypatch):
    cp = _SeqControlPlane()
    client = httpx.Client(base_url='http://127.0.0.1:8780', transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    monkeypatch.setenv('HERMES_AURORA_SESSIONS', '1')
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {}, 'platform_toolsets': {'cli': []}})
    try:
        with jobs.use_cron_store(tmp_path / 'cron'):
            job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local', model='fixture')
            db = SessionDB(tmp_path / 'state.db')
            try:
                assert db._aurora_primary is True
                runner = SimpleNamespace(_draining=False,
                                         session_store=SessionStore(tmp_path / 'sessions', GatewayConfig()),
                                         adapters={})
                authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id='test', db=db,
                                             epoch=begin_runtime_epoch(db, instance_id='test'))
                monkeypatch.setattr(authority, '_schedule', lambda ref: None)
                runner.session_authority = authority

                receipt = _submit(authority, job['id'], 'fire1')

                assert isinstance(receipt, dict) and receipt.get('session_id')
                sid = receipt['session_id']
                # The receipt lives in primary's state_meta store, inline, and reads back.
                raw = db.get_meta(POLICY_PREFIX + sid)
                assert raw is not None
                stored = local_receipt(db, sid)
                assert stored['session_id'] == sid
                assert 'config_ref_v1' not in stored['policy']
                # Its row and route are in the control plane, with the identity restore checks.
                row = db.get_session(stored['entry']['session_id'])
                assert row is not None
                assert row['session_key'] == stored['route']
                assert row['user_id'] == stored['principal_id']
                assert row['chat_id'] == stored['entry']['origin']['chat_id']
                assert json.loads(cp.routing['']['' + stored['route']])['session_id'] == stored['entry']['session_id']
                assert not (tmp_path / 'state.db').exists()

                # An exact retry of the same fire is idempotent: the same session, no second row.
                again = _submit(authority, job['id'], 'fire1')
                assert again['session_id'] == sid
                assert db.get_meta(POLICY_PREFIX + sid) == raw

                # The next fire is its own session.
                other = _submit(authority, job['id'], 'fire2')
                assert other['session_id'] != sid
                assert db.get_meta(POLICY_PREFIX + other['session_id']) is not None
            finally:
                db.close()
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        client.close()


def test_cron_fire_under_aurora_primary_polls_status_through_to_its_result(tmp_path, monkeypatch):
    """The firer's ``status`` poll after a primary-mode submit (hub: coglet-hub-session-checkin was
    paused "Cron execution unverified ... permission_denied" once submit stopped refusing): the
    admission lives in the control plane, so its read, the settled result and the poll must not go
    through the SQLite null connection."""
    from contextlib import nullcontext

    import pytest

    from cron import scheduler
    from gateway.config import Platform
    from gateway.session_contract import SessionRef
    from gateway.session_local_recovery import local_adapter_map
    from gateway.session_results import finish_result
    from hermes_state_runtime import RuntimeStoreError, claim_session_input, get_session_admission

    cp = _SeqControlPlane()
    client = httpx.Client(base_url='http://127.0.0.1:8780', transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    monkeypatch.setenv('HERMES_AURORA_SESSIONS', '1')
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {}, 'platform_toolsets': {'cli': []}})
    monkeypatch.setattr(run, '_profile_runtime_scope', lambda home: nullcontext())
    monkeypatch.setattr(scheduler, 'run_job',
                        lambda job, *, extra_prompt, execution_id, cancel_event: (True, 'doc', 'answer', None))
    try:
        with jobs.use_cron_store(tmp_path / 'cron'):
            job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local', model='fixture')
            db = SessionDB(tmp_path / 'state.db')
            try:
                runner = SimpleNamespace(_draining=False, _interrupting_remaining_work=False,
                                         session_store=SessionStore(tmp_path / 'sessions', GatewayConfig()),
                                         adapters={})
                authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id='test', db=db,
                                             epoch=begin_runtime_epoch(db, instance_id='test'))
                monkeypatch.setattr(authority, '_schedule', lambda ref: None)
                runner.session_authority = authority

                receipt = _submit(authority, job['id'], 'fire1')
                params = {'session_id': receipt['session_id'], 'admission_id': receipt['admission_id']}

                # The live failure: the first poll found no admission row and refused.
                assert asyncio.run(session_cron.operation(authority, 'status', params))['status'] == 'queued'
                assert get_session_admission(db, admission_id=receipt['admission_id'])['status'] == 'queued'

                row = claim_session_input(db, epoch=authority.epoch, session_id=receipt['session_id'])
                assert row['admission_id'] == receipt['admission_id']
                assert asyncio.run(session_cron.operation(authority, 'status', params))['status'] == 'started'

                policy = local_adapter_map(authority)[Platform.LOCAL].policies[receipt['session_id']]
                ref = SessionRef(authority.profile_id, receipt['session_id'])
                assert asyncio.run(session_cron.execute(authority, ref, row, policy)) == 'answer'
                captured = authority.pending_results[row['admission_id']]
                settled, response = finish_result(db, epoch=authority.epoch, row=row, response='answer',
                                                  outcome='completed', result=captured)
                assert settled['status'] == 'terminal' and response == 'answer'
                # A settlement retry reads the saved result back instead of failing.
                again, response = finish_result(db, epoch=authority.epoch, row=row, response='answer',
                                                outcome='completed', result=captured)
                assert again['status'] == 'terminal' and response == 'answer'

                state = asyncio.run(session_cron.operation(authority, 'status', params))
                assert state['status'] == 'terminal'
                assert state['result'] == [True, 'doc', 'answer', None]

                # A poll naming another session's admission is still refused.
                other = _submit(authority, job['id'], 'fire2')
                with pytest.raises(RuntimeStoreError, match='permission_denied'):
                    asyncio.run(session_cron.operation(authority, 'status', {
                        'session_id': other['session_id'], 'admission_id': receipt['admission_id']}))
                assert not (tmp_path / 'state.db').exists()
            finally:
                db.close()
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        client.close()
