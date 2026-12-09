"""Raw source reads never initialize, migrate or repair evidence."""
import sqlite3

import pytest

from persistence import ProfileScope
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite import SQLiteBackend
from persistence.conversation.sessions import NewSession


@pytest.mark.parametrize('family,verb', [('messages', 'original_messages'), ('usage', 'original_model_usage')])
@pytest.mark.parametrize('readonly', [False, True])
@pytest.mark.parametrize('state', ['absent', 'legacy', 'damaged', 'ready'])
def test_original_source_is_existing_ready_observation(tmp_path, family, verb, readonly, state):
    path = tmp_path / 'state.db'
    scope = ProfileScope(tmp_path, 'default')
    if state == 'legacy':
        with sqlite3.connect(path) as conn:
            conn.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY)')
        (tmp_path/'state.db-wal').unlink(missing_ok=True)
        (tmp_path/'state.db-shm').unlink(missing_ok=True)
    elif state == 'damaged':
        path.write_bytes(b'not a database')
    elif state == 'ready':
        writer = SQLiteBackend({scope.hermes_home_key: path})
        try:
            writer.open(scope).sessions.create(NewSession(session_id='existing', source='cli'))
        finally:
            writer.close()
        # A read-only WAL attach may create shared-memory coordination files.
        # Use rollback journal here to assert strict filesystem immutability.
        with sqlite3.connect(path) as conn:
            conn.execute('PRAGMA journal_mode=DELETE')
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    backend = SQLiteBackend({scope.hermes_home_key: path}, read_only=readonly)
    try:
        store = backend.open(scope)
        if state == 'ready':
            assert getattr(getattr(store, family), verb)() == ()
        else:
            with pytest.raises(PersistenceError):
                getattr(getattr(store, family), verb)()
        assert store._held is None
    finally:
        backend.close()
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before
