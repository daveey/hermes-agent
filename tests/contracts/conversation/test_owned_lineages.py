"""Owned lineage batches preserve the scalar membership/lineage boundary."""
import pytest

from persistence import SessionId
from persistence.conversation.sessions import NewSession, SessionLineageKind


@pytest.mark.parametrize('fork_kind', [None, SessionLineageKind.BRANCH, SessionLineageKind.DELEGATE])
def test_owned_lineages_matches_scalar_reads_with_forks_missing_duplicates_and_foreign(backend, scope_a, scope_b, fork_kind, tmp_path):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(session_id=SessionId('parent'), source='cli'))
    kwargs = {} if fork_kind is None else dict(lineage_kind=fork_kind)
    store.sessions.create(NewSession(session_id=SessionId('root'), source='cli',
                                     parent_session_id=SessionId('parent'), **kwargs))
    store.sessions.end(SessionId('root'), 'compression')
    for sid in ('tip', 'alternate'):
        store.sessions.create(NewSession(session_id=SessionId(sid), source='cli', parent_session_id=SessionId('root')))
    backend.open(scope_b).sessions.create(NewSession(session_id=SessionId('other-home'), source='cli'))
    ids = [SessionId(sid) for sid in ('root', 'tip', 'alternate', 'missing', 'other-home', 'tip')]
    expected = {sid: store.lineage.lineage(sid) for sid in ids if store.sessions.owns_session(sid)}
    assert store.lineage.owned_lineages(ids) == expected
    assert store.lineage.tips(ids) == {sid: store.lineage.tip(sid) for sid in ids}
    assert store.lineage.tips([]) == {}
    assert store.lineage.owned_lineages([]) == {}
    # A later call observes deletion rather than reusing a startup cache.
    store.sessions.delete(SessionId('alternate'), media_root=str(tmp_path / 'media'))
    assert SessionId('alternate') not in store.lineage.owned_lineages(ids)
