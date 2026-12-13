"""Read-only ACP picker understands canonical column-backed cwd."""
from acp_adapter.catalog import catalog_sessions
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures import native_store as fixtures

native_store = fixtures.native_store


def test_catalog_prefers_canonical_cwd_without_rewriting_storage(tmp_path, native_store):
    import copy
    _, cp = native_store
    with open_persistence(profile_scope(home=tmp_path)) as db:
        seed_session(db, 'canonical-acp', 'acp', cwd=str(tmp_path),
                     model_config={'cwd': '/stale-legacy-workspace'})
        seed_messages(db, 'canonical-acp', {'role': 'user', 'content': 'saved editor turn'})
    before = copy.deepcopy((cp.physical.rows, cp.physical.messages, cp.physical.clocks))
    rows = catalog_sessions(tmp_path, str(tmp_path))
    assert [row['session_id'] for row in rows] == ['canonical-acp']
    assert rows[0]['cwd'] == str(tmp_path)
    assert not catalog_sessions(tmp_path, '/stale-legacy-workspace')
    assert (cp.physical.rows, cp.physical.messages, cp.physical.clocks) == before
    assert not (tmp_path / "state.db").exists()
