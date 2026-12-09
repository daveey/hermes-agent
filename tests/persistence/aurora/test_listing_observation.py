"""Public listing scalability and pagination/refusal regressions."""

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.aurora.coordination_cp.listing_observation import ListingObservation, pages
from persistence.core.errors import PersistenceError
from persistence.conversation.sessions import SessionQuery, SessionWindow
from tests.persistence.aurora import test_catalog_listing_physical as listing

cp = listing.cp
loopback_only = listing.loopback_only


def test_list_and_prefix_never_download_unrelated_message_corpus(cp):
    with listing.database('normal') as conn:
        conn.execute("UPDATE sessions SET session_key='selected' WHERE id='old'")
        conn.executemany("INSERT INTO messages(session_id,role,content,timestamp) VALUES('new','user',?,?)",
                         [('unrelated message ' + str(i), 1700000000. + i) for i in range(100001)])
        cp.value = listing.wire(conn)
    repo = AuroraSessions(cp.ctx)
    result = repo.list_sessions(SessionQuery(session_key='selected', include_children=True), SessionWindow(limit=1))
    assert len(result) == 1 and result[0].session.session_id == 'old'
    assert [path.rsplit('/', 2)[-2:] for path, _ in cp.requests] == [
        ['metadata', 'page'], ['record', 'read'], ['messages', 'page']]
    assert all(body.get('session_id', 'old') == 'old' for _, body in cp.requests)
    cp.requests.clear()
    assert repo.resolve_id('ne') == 'new'
    assert len(cp.requests) == 1 and cp.requests[0][0].endswith('/metadata/page')
    assert 'session_id' not in cp.requests[0][1]


def test_selected_messages_page_and_raw_preview_order(cp):
    with listing.database('normal') as conn:
        conn.execute('DELETE FROM messages')
        conn.executemany("INSERT INTO messages(session_id,role,content,timestamp) VALUES('old','user',?,?)",
                         [('later', 1700000200. - i) for i in range(204)])
        conn.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES('old','user','first',1)")
        cp.value = listing.wire(conn)
        repo = listing.helpers.original(conn)
        holder = repo._store.holder()
        holder.flush_token_counts = lambda: None
        repo._store.holder = lambda: holder
        expected = repo.summary('old')
    assert AuroraSessions(cp.ctx).summary('old') == expected
    requests = [body for path, body in cp.requests if path.endswith('/messages/page')]
    assert len(requests) == 3 and requests[0]['after'] == 0
    assert all(body['session_id'] == 'old' for body in requests)


def test_metadata_pages_restore_original_order_and_prefix_ambiguity(cp):
    with listing.database('normal') as conn:
        conn.execute('DELETE FROM messages')
        conn.execute('DELETE FROM sessions')
        conn.executemany("INSERT INTO sessions(id,source,started_at) VALUES(?,'cli',1700000000)",
                         [(f's-{i:04}',) for i in reversed(range(2005))])
        cp.value = listing.wire(conn)
        expected = listing.helpers.original(conn).list_sessions(SessionQuery(include_children=True), SessionWindow(limit=1))
    repo = AuroraSessions(cp.ctx)
    assert repo.list_sessions(SessionQuery(include_children=True), SessionWindow(limit=1)) == expected
    cp.requests.clear()
    assert repo.resolve_id('s-2004') == 's-2004'
    assert len(cp.requests) == 3
    assert repo.resolve_id('s-200') is None
    assert all(path.endswith('/metadata/page') for path, _ in cp.requests)


@pytest.mark.parametrize('cursor', [0, True, [], '', 'repeat'])
def test_page_cursor_malformed_or_repeated_refuses(cursor):
    class Client:
        def call(self, route, **args):
            return dict(version=1, sessions=[], next_cursor=cursor)
    with pytest.raises(PersistenceError):
        list(pages(Client(), 'metadata/page', 'sessions'))


def test_empty_filtered_receipt_page_follows_cursor():
    calls = []
    class Client:
        def call(self, route, **args):
            calls.append(args['after'])
            return dict(version=1, receipts=[], next_cursor=123 if args['after'] is None else None)
    assert list(pages(Client(), 'receipts/page', 'receipts')) == [[], []]
    assert calls == [None, 123]


@pytest.mark.parametrize('route,label,version,limit', [
    ('metadata/page','sessions',2,1000),('messages/page','messages',1,100),
    ('receipts/page','receipts',1,100)])
def test_page_budget_is_route_specific_and_oversized_response_refuses(route,label,version,limit):
    class Client:
        extra = 0
        def call(self,path,**args):
            assert args['limit'] == limit
            return dict(version=version,**{label:[{}]*(limit+self.extra)},next_cursor=None)
    client = Client()
    assert len(next(pages(client,route,label))) == limit
    client.extra = 1
    with pytest.raises(PersistenceError):
        list(pages(client,route,label))


def test_metadata_observation_does_not_load_receipts_or_prompts(cp):
    with listing.database('normal') as conn:
        cp.value = listing.wire(conn)
    obs = ListingObservation(cp.ctx)
    assert obs.rows.keys() == {'old', 'new', 'other'}
    assert len(cp.requests) == 1
    assert obs._receipts is None and obs._records == {} and obs._messages == {}


def test_owner_qualified_addresses_resolve_only_observed_original_ids(cp):
    with listing.database('normal') as conn:
        cp.value = listing.wire(conn)
    obs = ListingObservation(cp.ctx)
    physical = cp.ctx.coordination_owner.install_id + ':old'
    assert obs.record(physical) == obs.record('old')
    assert obs.messages(physical) == obs.messages('old')
    assert all(body.get('session_id', 'old') == 'old' for _, body in cp.requests)
    assert obs._original_id('f' * 32 + ':old') == 'f' * 32 + ':old'
    assert obs._original_id(cp.ctx.coordination_owner.install_id + ':absent').endswith(':absent')


@pytest.mark.parametrize('representation', ['typed_legacy', 'projected'])
def test_disjoint_legacy_is_not_an_original_or_mutation_cut(cp, representation):
    with listing.database('normal') as conn:
        cp.value = listing.wire(conn)
    def damage(value):
        value['sessions'][0]['representation'] = representation
    cp.damage = damage
    with pytest.raises(PersistenceError):
        AuroraSessions(cp.ctx).resolve_id('old')
