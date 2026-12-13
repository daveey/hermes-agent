"""Native fixture keeps typed message appends visible to original-record readers."""
from acp_adapter.catalog import catalog_sessions
from persistence.conversation.messages import NewMessage, ReplaceMode
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures import native_store as fixtures

native_store = fixtures.native_store


def test_native_append_is_visible_to_catalogue(native_store, tmp_path):
    store, cp = native_store
    seed_session(store.persistence, 'editor', 'acp', cwd=str(tmp_path))
    store.persistence.messages.replace_transcript('editor', [
        NewMessage.from_live({'role': 'user', 'content': 'original question'}),
        NewMessage.from_live({'role': 'assistant', 'content': 'original answer'}),
    ], ReplaceMode.DESTRUCTIVE)
    assert len(cp.physical.messages) == 2
    cp.runtime_wires.clear()  # Original-record history predates the typed client.
    owner = next(iter(cp.owners))
    status, appended = cp.dispatch('POST', '/v1/sessions/editor/messages', {
        'physical_owner': dict(zip(('install_id', 'profile_home'), owner)),
        'role': 'user', 'content': 'saved editor turn',
    })
    assert status == 201
    ids = [appended['message']['id']]
    rows = catalog_sessions(tmp_path, str(tmp_path))
    assert [row['session_id'] for row in rows] == ['editor']
    assert rows[0]['cwd'] == str(tmp_path)
    owner = next(iter(cp.runtime_wires))
    assert cp.physical.rows[(owner, 'editor')]['message_count'] == 3
    assert [m['content'] for _, m in cp.physical.messages] == [
        'original question', 'original answer', 'saved editor turn',
    ]
    assert ids == [cp.physical.messages[-1][1]['id']]


def test_typed_append_preserves_identity_and_metadata(native_store):
    store, cp = native_store
    seed_session(store.persistence, 'editor', 'acp')
    owner = next(iter(cp.owners))
    scope = dict(zip(('install_id', 'profile_home'), owner))
    payload = dict(physical_owner=scope, role='assistant', content='encoded',
                   message_uid='stable-id', metadata={'content_encoding': 'json', 'reasoning': 'why'})
    status, appended = cp.dispatch('POST', '/v1/sessions/editor/messages', payload)
    assert status == 201
    cp.runtime_wires.clear()
    status, read = cp.dispatch('GET', '/v1/sessions/editor/messages', {'physical_owner': scope})
    assert status == 200
    assert read['messages'] == [appended['message']]


def test_catalogue_scopes_duplicate_ids_to_owner(native_store):
    import copy

    store, cp = native_store
    seed_session(store.persistence, 'editor', 'acp', cwd='/owner-a')
    owner = next(iter(cp.owners))
    foreign = (owner[0], owner[1] + '-other')
    cp.physical.rows[(foreign, 'editor')] = copy.deepcopy(cp.physical.rows[(owner, 'editor')])
    cp.physical.rows[(foreign, 'editor')]['cwd'] = '/owner-b'
    status, read = cp.dispatch('GET', '/v1/sessions', {
        'install_id': owner[0], 'profile_home': owner[1], 'include_children': 'true',
    })
    assert status == 200
    assert [row['cwd'] for row in read['sessions']] == ['/owner-a']
