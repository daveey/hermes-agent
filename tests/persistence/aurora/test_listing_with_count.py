"""Request-local list/count reuse without changing either query's semantics."""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.conversation.sessions import SessionCountQuery, SessionOrder, SessionQuery, SessionWindow
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import listing_wire, test_catalog_listing_physical as listing
from tests.persistence.aurora.test_typed_listing import install

cp = listing.cp
loopback_only = listing.loopback_only


@pytest.mark.parametrize('kind', ['normal', 'hidden', 'archived', 'pin', 'local', 'compression', 'reset'])
@pytest.mark.parametrize('compact', [False, True])
def test_original_combined_matches_independent_list_and_count(cp, kind, compact):
    with listing.database(kind) as conn:
        cp.value = listing.wire(conn)
        query = SessionQuery(include_pinned=True, order=SessionOrder.LAST_ACTIVE)
        count_query = SessionCountQuery(exclude_children=True)
        window = SessionWindow(limit=1, offset=1)
        original = listing.helpers.original(conn)
        expected = (original.list_sessions(query, window, compact_rows=compact),
                    original.count_sessions(count_query))
    actual = AuroraSessions(cp.ctx).list_sessions_with_count(
        query, count_query, window, compact_rows=compact)
    assert actual == expected
    assert len([p for p, _ in cp.requests if p == listing_wire.METADATA_PATH]) == 1
    assert all('/catalog/' not in p for p, _ in cp.requests)
    assert not cp.ctx.scope.profile_dir.exists()


def test_typed_combined_preserves_distinct_total_and_pin_backfill(cp):
    rows = install(cp, count=4)
    rows[0]['session']['hidden'] = True
    rows[1]['session'].update(archived=True, pinned=True)
    repo = AuroraSessions(cp.ctx)
    query = SessionQuery(include_children=True, include_pinned=True,
                         order=SessionOrder.LAST_ACTIVE, search_text='no-match')
    count_query = SessionCountQuery(include_archived=True)
    entries, total = repo.list_sessions_with_count(query, count_query, SessionWindow(limit=1))
    # Search filters the normal window, but pin backfill ignores search; the
    # total independently includes hidden and archived rows.
    assert [e.session.session_id for e in entries] == ['t-001']
    assert total == 4
    assert len([p for p, _ in cp.requests if p == listing_wire.METADATA_PATH]) == 1
    assert all(b.get('session_id') == 't-001' for p, b in cp.requests if p != listing_wire.METADATA_PATH)


def test_combined_observation_expires_at_return(cp):
    rows = install(cp)
    repo = AuroraSessions(cp.ctx)
    query = SessionQuery(include_children=True, session_key='selected')
    count_query = SessionCountQuery()
    first, total = repo.list_sessions_with_count(query, count_query, SessionWindow(limit=1))
    assert len(first) == 1 and total == 3
    rows[0]['session']['archived'] = True
    second, total = repo.list_sessions_with_count(query, count_query, SessionWindow(limit=1))
    assert second == () and total == 2
    assert len([p for p, _ in cp.requests if p == listing_wire.METADATA_PATH]) == 2


def test_combined_metadata_pages_once_and_enriches_only_selected(cp):
    with listing.database('normal') as conn:
        conn.execute('DELETE FROM messages')
        conn.execute('DELETE FROM sessions')
        conn.executemany("INSERT INTO sessions(id,source,started_at) VALUES(?,'cli',1700000000)",
                         [(f's-{i:04}',) for i in reversed(range(2005))])
        cp.value = listing.wire(conn)
    entries, total = AuroraSessions(cp.ctx).list_sessions_with_count(
        SessionQuery(include_children=True, order=SessionOrder.LAST_ACTIVE, id_query='s-0000'),
        SessionCountQuery(), SessionWindow(limit=1))
    assert [e.session.session_id for e in entries] == ['s-0000']
    assert total == 2005
    metadata = [b for p, b in cp.requests if p == listing_wire.METADATA_PATH]
    assert [b['after'] for b in metadata] == [None, 's-0999', 's-1999']
    assert all(b.get('session_id') == 's-0000' for p, b in cp.requests if p != listing_wire.METADATA_PATH)


@pytest.mark.parametrize('phase', ['metadata', 'record'])
def test_combined_refusal_never_falls_back_to_a_partial_total(cp, phase):
    install(cp)
    if phase == 'metadata':
        cp.reply = (409, dict(detail=dict(reason='storage_unavailable')))
    else:
        respond = cp.respond
        def malformed_record(path, body):
            value = respond(path, body)
            if path.endswith('/read'):
                value['provenance'] = 'projected'
            return value
        cp.respond = malformed_record
    with pytest.raises(PersistenceError):
        AuroraSessions(cp.ctx).list_sessions_with_count(
            SessionQuery(include_children=True, session_key='selected'),
            SessionCountQuery(), SessionWindow(limit=1))
    assert len([p for p, _ in cp.requests if p == listing_wire.METADATA_PATH]) == 1


def test_non_coordination_combined_delegates_existing_queries_unchanged(cp):
    repo = AuroraSessions(replace(cp.ctx, coordination_owner=None))
    query = SessionQuery(include_pinned=True)
    count_query = SessionCountQuery(include_archived=True, exclude_children=True)
    window = SessionWindow(limit=7, offset=2)
    repo.list_sessions = Mock(return_value=('entry',))
    repo.count_sessions = Mock(return_value=42)
    assert repo.list_sessions_with_count(query, count_query, window, compact_rows=True) == (('entry',), 42)
    repo.list_sessions.assert_called_once_with(query, window, compact_rows=True)
    repo.count_sessions.assert_called_once_with(count_query)
    assert cp.requests == []
