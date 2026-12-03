"""Rename pre-fill is served by the session owner, including its profile secrets."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.conversation.messages import NewMessage
from tests.waiting import async_wait_until


@pytest.mark.parametrize('key', ['session_key', 'session_id'])
@pytest.mark.parametrize('title', ['owner title', None])
@pytest.mark.asyncio
async def test_title_suggestion_uses_owner_transcript_and_secrets(tmp_path, monkeypatch, key, title):
    from agent import secret_scope
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authorities import owner_scope
    from gateway.session_authority import SessionAuthority
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session
    from hermes_constants import get_hermes_home

    root = tmp_path / 'home'
    home = root / 'profiles' / 'helper'
    home.mkdir(parents=True)
    (root / '.env').write_text('TITLE_PROBE_KEY=wrong-profile\n')
    (home / '.env').write_text('TITLE_PROBE_KEY=owner-secret\n')
    (home / 'config.yaml').write_text('{}\n')
    monkeypatch.setenv('HERMES_HOME', str(root))
    store = SessionStore(home / 'sessions', GatewayConfig())
    persistence = store.persistence
    runner = SimpleNamespace(config=GatewayConfig(multiplex_profiles=True),
                             session_store=store, _session_db=store._db, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None)
    authority = SessionAuthority(runner, profile_id=str(home), instance_id='owner', persistence=persistence,
                                 epoch=persistence.runtime.begin_epoch(instance_id='owner'))
    frames = []

    async def write(frame):
        frames.append(frame)
        return True

    connection = AuthorityConnection(authority, SimpleNamespace(write_async=write), {'user_id': 'human'})
    authority._native_legacy_transports = {connection.actor.transport_id: connection.actor}
    seen = []

    def suggest(messages):
        seen.append((get_hermes_home(), secret_scope.get_secret('TITLE_PROBE_KEY'), messages))
        return title

    monkeypatch.setattr('agent.title_generator.suggest_short_name', suggest)
    previous = secret_scope.is_multiplex_active()
    secret_scope.set_multiplex_active(True)
    try:
        with owner_scope(authority):
            ref = create_local_session(authority, connection.actor,
                                       dict(request_id='title', source='gui', cwd=str(tmp_path), model='test-model', toolsets=[]))
        persistence.messages.append(ref.session_id, NewMessage(role='user', content='owner transcript'))
        before = persistence.sessions.get(ref.session_id)
        result = await connection.dispatch({'id': 1, 'method': 'session.title.suggest',
                                            'params': {key: ref.session_id, 'profile': 'helper'}})
        assert result is None, result
        await async_wait_until(lambda: bool(frames))
        assert frames[0]['result'] == {'session_key': ref.session_id, 'title': title}
        assert seen[0][:2] == (home, 'owner-secret')
        assert any(message['content'] == 'owner transcript' for message in seen[0][2])
        assert persistence.sessions.get(ref.session_id).title == before.title
        for params, reason in (
            ({}, 'invalid_params'),
            ({key: 'missing'}, 'not_found'),
            ({key: ref.session_id, 'profile': 'other'}, 'profile_mismatch'),
        ):
            refused = await connection.dispatch({'id': 2, 'method': 'session.title.suggest', 'params': params})
            assert refused['error']['message'] == reason
        connection.actor = replace(connection.actor, capabilities=frozenset())
        refused = await connection.dispatch({'id': 3, 'method': 'session.title.suggest',
                                             'params': {key: ref.session_id}})
        assert refused['error']['message'] == 'permission_denied'
        assert len(seen) == 1
    finally:
        await connection.close()
        store.close_all_db_handles()
        secret_scope.set_multiplex_active(previous)


@pytest.mark.asyncio
async def test_title_suggestion_reads_rotated_lineage_tip_and_legacy_session(tmp_path, monkeypatch):
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import SessionAuthority
    from gateway.session_controls import AuthorityConnection
    from persistence.conversation.sessions import NewSession

    home = tmp_path / 'home'
    home.mkdir(parents=True)
    (home / 'config.yaml').write_text('{}\n')
    monkeypatch.setenv('HERMES_HOME', str(home))
    store = SessionStore(home / 'sessions', GatewayConfig())
    persistence = store.persistence
    runner = SimpleNamespace(config=GatewayConfig(), session_store=store, _session_db=store._db, adapters={},
                             _draining=False, _cached_agent_for=lambda route: None)
    authority = SessionAuthority(runner, profile_id=str(home), instance_id='owner', persistence=persistence,
                                 epoch=persistence.runtime.begin_epoch(instance_id='owner'))
    frames = []

    async def write(frame):
        frames.append(frame)
        return True

    connection = AuthorityConnection(authority, SimpleNamespace(write_async=write), {'user_id': 'human'})
    authority._native_legacy_transports = {connection.actor.transport_id: connection.actor}
    seen = []
    monkeypatch.setattr('agent.title_generator.suggest_short_name', lambda msgs: (seen.append(msgs), 'rotated name')[1])
    try:
        # Receipt-less legacy local root rotated to a child segment: reading root must still include child turns.
        persistence.sessions.create(NewSession(
            session_id='legacy-root', source='cli', model='test-model'))
        persistence.messages.append('legacy-root', NewMessage(role='user', content='opening turn'))
        persistence.sessions.end('legacy-root', 'compression')
        persistence.sessions.create(NewSession(
            session_id='legacy-tip', source='cli', model='test-model',
            parent_session_id='legacy-root'))
        persistence.messages.append('legacy-tip', NewMessage(role='user', content='post-rotation turn'))

        result = await connection.dispatch({'id': 1, 'method': 'session.title.suggest',
                                            'params': {'session_key': 'legacy-root'}})
        assert result is None, result
        await async_wait_until(lambda: bool(frames))
        assert frames[0]['result'] == {'session_key': 'legacy-root', 'title': 'rotated name'}
        contents = [m['content'] for m in seen[0]]
        assert 'opening turn' in contents
        assert 'post-rotation turn' in contents
    finally:
        await connection.close()
        store.close_all_db_handles()
