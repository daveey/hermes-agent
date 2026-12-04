"""Opt-in cross-repository proof using real PG17, CP, gateway and mounted UI.

Run with HERMES_NOTICE_CP_ROOT=<CP checkout> and
HERMES_NOTICE_TEST_DATABASE_URL=postgresql://...@127.0.0.1:<port>/notice_<disposable>.
Never point this at production. Normal CI's wire/component tests need no CP tree.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
import uuid
from urllib.parse import urlsplit

import httpx
import pytest
import uvicorn
from fastapi import FastAPI


@contextmanager
def server(app):
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    origin = f'http://127.0.0.1:{listener.getsockname()[1]}'
    runner = uvicorn.Server(uvicorn.Config(app, log_level='error'))
    thread = threading.Thread(target=runner.run, kwargs={'sockets': [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not runner.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(.01)
        assert runner.started, 'isolated fixture server did not start'
        yield origin
    finally:
        runner.should_exit = True
        thread.join(15)
        listener.close()
        assert not thread.is_alive(), 'fixture server did not stop'


def complete(client, sid):
    created = client.post('/v1/cards', json={
        'title': 'composed notice', 'lane': 'default', 'owning_session_id': sid, 'assignee': 'default'})
    assert created.status_code == 201, created.text
    claim = client.post('/v1/leases/claim', json={
        'worker_id': 'composed-worker', 'capabilities': ['linux', 'pool:worker'], 'max_claims': 1})
    assert claim.status_code == 200, claim.text
    lease = claim.json()['leases'][0]
    assert lease['card']['id'] == created.json()['card']['id']
    done = client.post(f"/v1/leases/{lease['run_id']}/complete", json={
        'lease_token': lease['lease_token'], 'summary': 'composed done'})
    assert done.status_code == 200, done.text
    return lease


@pytest.mark.parametrize("mode", ["complete", "archive"])
@pytest.mark.spawns_gateway_lookalike  # pnpm --filter hermes runs/reaps vitest, not a gateway daemon.
def test_real_cp_to_authenticated_gateway_to_mounted_projection(tmp_path, monkeypatch, mode):
    cp_root = os.environ.get('HERMES_NOTICE_CP_ROOT')
    dsn = os.environ.get('HERMES_NOTICE_TEST_DATABASE_URL')
    if not cp_root or not dsn:
        pytest.skip('requires explicit disposable CP checkout + PG17 database')
    target = urlsplit(dsn)
    assert target.hostname == '127.0.0.1' and target.path.startswith('/notice_'), 'disposable localhost DB required'
    monkeypatch.syspath_prepend(cp_root)
    from hermes_control_plane.app import create_app
    from hermes_control_plane.blobs import LocalBlobStore
    from hermes_control_plane.config import Settings

    from hermes_cli import web_server
    from hermes_cli.web_routers.sessions import manage_router

    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    monkeypatch.setenv('HERMES_CONTROL_PLANE_TOKEN', 'fixture-cp-token')
    monkeypatch.setattr(web_server, '_SESSION_TOKEN', 'fixture-gateway-token')
    gateway = FastAPI()
    gateway.state.auth_required = False
    gateway.include_router(manage_router)
    cp = create_app(settings=Settings(database_url=dsn, auto_migrate=True, api_token='fixture-cp-token',
        auto_vetter_enabled=False, reaper_interval_seconds=0),
        blob_store=LocalBlobStore(tmp_path / 'blobs'), enable_reaper=False)
    with server(cp) as cp_origin:
        monkeypatch.setenv('HERMES_CONTROL_PLANE_URL', cp_origin)
        with httpx.Client(base_url=cp_origin, headers={'Authorization': 'Bearer fixture-cp-token'}, trust_env=False) as client:
            sid = 'notice-composed-' + uuid.uuid4().hex
            response = client.post('/v1/sessions', json={'id': sid, 'source': 'desktop', 'profile_name': 'default'})
            assert response.status_code == 201, response.text
            if mode == "complete":
                lease = complete(client, sid)
                assert lease['card']['worker_session_id'] != sid
            else:
                created = client.post('/v1/cards', json={
                    'title': 'Superseded slice', 'lane': 'default', 'owning_session_id': sid,
                    'metadata': {'pr': 'https://github.com/example/replacement/pull/12'}})
                assert created.status_code == 201, created.text
                cid = created.json()['card']['id']
                archived = client.post(f'/v1/cards/{cid}/archive', json={
                    'actor': 'other-profile', 'note': 'Superseded by replacement'})
                assert archived.status_code == 200, archived.text
                # The exact backend row used by the sidebar derives an unread
                # badge without a turn lease, messages or agent invocation.
                from hermes_cli.aurora_sessions_rows import aurora_session_to_desktop_row
                raw_session = client.get(f'/v1/sessions/{sid}').json()['session']
                assert aurora_session_to_desktop_row(raw_session)['unread'] is True
                assert raw_session['active_turn_state'] == 'idle'
                from persistence.aurora._base import Context
                from persistence.aurora._messages import AuroraMessages
                from persistence.aurora._transport import AuroraTransport
                from persistence.core.context import ProfileScope
                from hermes_cli.control_plane import ControlPlaneClient
                from agent.card_notices.context import owner_notice_context
                from types import SimpleNamespace
                adapter = AuroraMessages(Context(
                    AuroraTransport(client=ControlPlaneClient()), ProfileScope(home, 'default'), False))
                agent = SimpleNamespace(session_id=sid, _session_db=object(),
                                        persistence=SimpleNamespace(read_only=False, messages=adapter))
                context = owner_notice_context(agent)
                assert 'card.archived' in context and 'other-profile' in context
                assert 'Superseded by replacement' in context
                assert 'https://github.com/example/replacement/pull/12' in context
            raw = client.get(f'/v1/sessions/{sid}/events', params={'profile_name': 'default'})
            assert raw.status_code == 200, raw.text
            event_ids = [e['id'] for e in raw.json()['events'] if e['event_kind'] == ('card.completed' if mode == 'complete' else 'card.archived')]
            assert len(event_ids) == 1
            before = client.get(f'/v1/sessions/{sid}/notices', params={'profile_name': 'default'})
            assert before.json()['notices'] == []  # unloaded; raw history did not consume
            with server(gateway) as gateway_origin:
                env = dict(os.environ)
                env.update(HERMES_NOTICE_FIXTURE_ORIGIN=gateway_origin,
                    HERMES_NOTICE_FIXTURE_TOKEN='fixture-gateway-token', HERMES_NOTICE_FIXTURE_SESSION=sid,
                    HERMES_NOTICE_FIXTURE_PROFILE='default', HERMES_NOTICE_FIXTURE_EVENT=str(event_ids[0]))
                root = Path(__file__).resolve().parents[2]
                # Use the activated/pinned Node and pnpm supplied by the runner.
                # A second Node interpreter has no projection cache: replay must
                # recover the same single keyed row through the real ChatView.
                for attempt in range(2):
                    proof = subprocess.run(['pnpm', '--filter', 'hermes', 'exec', 'vitest', 'run', '--project', 'ui',
                        'src/app/chat/session-notices.test.tsx', '-t',
                        'composed authenticated gateway'], cwd=root, env=env, capture_output=True, text=True, timeout=120, check=False)
                    assert proof.returncode == 0, proof.stdout + proof.stderr
                    print(f'Fresh UI interpreter {attempt + 1}:\n{proof.stdout}')
                # The same authenticated production gateway exposes read-only inbox replay.
                with httpx.Client(base_url=gateway_origin, trust_env=False) as gateway_client:
                    assert gateway_client.get(f'/api/sessions/{sid}/notices').status_code == 401
                    headers = {'Authorization': 'Bearer fixture-gateway-token'}
                    replay = gateway_client.get(f'/api/sessions/{sid}/notices', headers=headers)
                    assert replay.status_code == 200, replay.text
                    assert [n['event_id'] for n in replay.json()['notices']] == event_ids
                    again = gateway_client.post(f'/api/sessions/{sid}/notices/receive', headers=headers, json={})
                    assert again.status_code == 200 and again.json()['materialized_count'] == 0
                    assert gateway_client.get(f'/api/sessions/{sid}/notices?profile=other', headers=headers).status_code == 403
            after = client.get(f'/v1/sessions/{sid}/notices', params={'profile_name': 'default'})
            assert [n['event_id'] for n in after.json()['notices']] == event_ids
