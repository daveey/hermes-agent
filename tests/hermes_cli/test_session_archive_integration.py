"""End-to-end HTTP integration tests for archiving and unarchiving sessions.

Exercises the exact Desktop/Web flow (GET /api/sessions/{id}/mutation-snapshot ->
PATCH /api/sessions/{id} with {archived, pinned}) through the real FastAPI
manage_router and persistence store, including concurrent mark-read / revision_conflict
recovery.
"""
import httpx
import pytest
from fastapi import FastAPI

from hermes_cli.web_routers.sessions import manage_router
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session

AUTH = {'Authorization': 'Bearer archive-test-token'}


def _app(tmp_path, monkeypatch):
    from hermes_cli import web_server
    monkeypatch.setattr(web_server, '_SESSION_TOKEN', 'archive-test-token')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    app = FastAPI()
    app.include_router(manage_router)
    return app


@pytest.mark.asyncio
async def test_session_archive_unarchive_and_conflict_retry_roundtrip(tmp_path, monkeypatch, aurora_test_peer):
    aurora_test_peer.serve_latest_epoch = True
    app = _app(tmp_path, monkeypatch)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, 'arch-e2e', 'gui')
        # An owner (gateway) epoch already exists; the direct remote-sidebar path never allocates one.
        store.runtime.begin_epoch(instance_id='owner')
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url='http://localhost',
            headers=AUTH,
        ) as client:
            # 1. Pin the session first (simulates archiving a pinned session).
            snap0 = (await client.get('/api/sessions/arch-e2e/mutation-snapshot')).json()
            assert snap0['exists'] is True
            pin = await client.patch('/api/sessions/arch-e2e', json={
                'request_id': 'req-pin-1',
                'expected_revision': snap0['runtime_revision'],
                'expected_generation': snap0['runtime_generation'],
                'pinned': True,
            })
            assert pin.status_code == 200, pin.text

            # 2. Simulate the exact click-to-select (unread: false) + Archive race:
            #    both read the same snapshot revision; mark-read wins, stale archive gets 409,
            #    and retrying with a fresh mutation-snapshot commits archived=True, pinned=False.
            snap_raced = (await client.get('/api/sessions/arch-e2e/mutation-snapshot')).json()
            mark_read = await client.patch('/api/sessions/arch-e2e', json={
                'request_id': 'req-read-1',
                'expected_revision': snap_raced['runtime_revision'],
                'expected_generation': snap_raced['runtime_generation'],
                'unread': False,
            })
            assert mark_read.status_code == 200, mark_read.text

            stale_archive = await client.patch('/api/sessions/arch-e2e', json={
                'request_id': 'req-arch-stale',
                'expected_revision': snap_raced['runtime_revision'],
                'expected_generation': snap_raced['runtime_generation'],
                'archived': True,
                'pinned': False,
            })
            assert (stale_archive.status_code, stale_archive.json()['detail']) == (409, 'revision_conflict')

            snap_fresh = (await client.get('/api/sessions/arch-e2e/mutation-snapshot')).json()
            assert snap_fresh['runtime_revision'] == snap_raced['runtime_revision'] + 1
            archived = await client.patch('/api/sessions/arch-e2e', json={
                'request_id': 'req-arch-retry',
                'expected_revision': snap_fresh['runtime_revision'],
                'expected_generation': snap_fresh['runtime_generation'],
                'archived': True,
                'pinned': False,
            })
            assert archived.status_code == 200, archived.text

            row = session_row(store, 'arch-e2e')
            assert row is not None
            assert bool(row['archived']) is True
            assert bool(row['pinned']) is False

            # 3. Unarchive restores archived=False cleanly.
            snap_unarch = (await client.get('/api/sessions/arch-e2e/mutation-snapshot')).json()
            unarchived = await client.patch('/api/sessions/arch-e2e', json={
                'request_id': 'req-unarch-1',
                'expected_revision': snap_unarch['runtime_revision'],
                'expected_generation': snap_unarch['runtime_generation'],
                'archived': False,
            })
            assert unarchived.status_code == 200, unarchived.text

            row_after = session_row(store, 'arch-e2e')
            assert row_after is not None
            assert bool(row_after['archived']) is False
