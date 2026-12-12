"""A thread main's in-process ACP server wrote resumes on the route it saved (``model_config``).

Main's ``SessionManager._persist`` stored the session's provider, base_url and api_mode in
``model_config`` (and, on older rows, the workspace too) and ``_restore`` rebuilt the agent from them.
Adoption under the gateway must keep that route rather than the profile's current endpoint.
"""
"""A pre-authority Desktop chat stamped its own ``local-`` ID as ``chat_id`` and has no receipt.

``session.resume`` answered ``storage_unavailable`` for it (receipt refused at ``raw_receipt``), so a
Relay/Concierge send failed 503. A self-stamped ID is not a canonical identity: the resume adopts it
like any other unrouted legacy row.
"""
import pytest

from gateway.session_contract import SessionActor
from tests.fixtures.storage_seed import seed_session


async def _authority(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_local_migration import bind_native_transport

    monkeypatch.setattr(run, '_load_gateway_config', lambda: {
        'model': {'default': 'profile-model', 'provider': 'openrouter',
                  'base_url': 'https://openrouter.ai/api/v1'},
        'platform_toolsets': {'gui': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None)
    authority = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='fixture')
    actor = SessionActor('uid:1000', str(tmp_path), frozenset({'session:read', 'session:create'}), 'native')
    bind_native_transport(authority, actor, {'provider': 'local', 'profile_id': str(tmp_path),
                                             'instance_id': 'fixture'})
    return store, authority, actor


@pytest.mark.asyncio
async def test_self_stamped_desktop_chat_is_adopted_not_refused(tmp_path, monkeypatch):
    from gateway.session_local_migration import resolve_local_target
    store, authority, actor = await _authority(tmp_path, monkeypatch)
    sid = 'local-' + 'ab' * 32
    seed_session(authority.persistence, sid, 'desktop', model='saved-model', chat_id=sid)
    try:
        ref = resolve_local_target(authority, actor, sid)
        assert ref.session_id == sid
        assert authority.persistence.bindings.receipt(sid).legacy_session_id == sid
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_copied_chat_id_of_another_session_is_still_refused(tmp_path, monkeypatch):
    from gateway.session_local_migration import resolve_local_target
    from persistence.core.errors import AuthorityRefusal
    store, authority, actor = await _authority(tmp_path, monkeypatch)
    sid, other = 'local-' + 'cd' * 32, 'local-' + 'ef' * 32
    seed_session(authority.persistence, sid, 'desktop', model='saved-model', chat_id=other)
    try:
        with pytest.raises(AuthorityRefusal):
            resolve_local_target(authority, actor, sid)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_adopted_self_stamped_chat_restores_without_user_or_route_stamps(tmp_path, monkeypatch):
    """The adopted row keeps its own chat id but no route/user stamp: restore must not call it a mismatch."""
    from gateway.session_local_migration import resolve_local_target
    from gateway.session_local_recovery import owned_receipt
    store, authority, actor = await _authority(tmp_path, monkeypatch)
    sid = 'local-' + '12' * 32
    seed_session(authority.persistence, sid, 'desktop', model='saved-model', chat_id=sid)
    try:
        import dataclasses
        resolve_local_target(authority, actor, sid)
        # The live row: only its own chat id, no route or user stamp.
        row = dataclasses.replace(authority.persistence.sessions.get(sid), session_key=None, user_id=None)
        receipt = owned_receipt(authority, sid, stored=row)[0]
        assert receipt['legacy_session_id'] == sid
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_adopted_legacy_row_with_foreign_user_still_refuses_restore(tmp_path, monkeypatch):
    from gateway.session_local_migration import resolve_local_target
    from gateway.session_local_recovery import owned_receipt
    store, authority, actor = await _authority(tmp_path, monkeypatch)
    sid = 'local-' + '34' * 32
    seed_session(authority.persistence, sid, 'desktop', model='saved-model', chat_id=sid)
    try:
        resolve_local_target(authority, actor, sid)
        import dataclasses
        row = dataclasses.replace(authority.persistence.sessions.get(sid), session_key=None,
                                  user_id='uid:someone-else')
        with pytest.raises(ValueError, match='stored identity mismatch'):
            owned_receipt(authority, sid, stored=row)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_bound_desktop_row_without_chat_id_resolves_to_itself(tmp_path, monkeypatch):
    """A Desktop chat adopted under its own id (receipt bound, no chat_id column) resumes, not not_found."""
    from gateway.session_local_migration import resolve_local_target
    store, authority, actor = await _authority(tmp_path, monkeypatch)
    sid = "20261209_073715_7d0ce3"
    seed_session(authority.persistence, sid, "desktop", model="saved-model")
    try:
        assert resolve_local_target(authority, actor, sid).session_id == sid
        # The live hub row: receipt-bound, but its chat_id column was never stamped.
        import dataclasses
        sessions = authority.persistence.sessions
        real_get = sessions.get
        monkeypatch.setattr(sessions, "get", lambda s: (
            dataclasses.replace(real_get(s), chat_id=None) if s == sid else real_get(s)))
        assert resolve_local_target(authority, actor, sid).session_id == sid
    finally:
        store.close_all_db_handles()
