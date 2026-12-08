"""The same raw route identity selector fences source and destination."""
import json
import sqlite3
from contextlib import closing

import pytest

from persistence.aurora.coordination_cp import origin_routing
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_origin_source as source
from tests.persistence.aurora import test_origin_reconciliation as publication

retained = source.retained
owner = publication.owner


def alias(sid, *, reverse=False):
    values = [sid, 'foreign'] if not reverse else ['foreign', sid]
    return '{"session_id":'+json.dumps(values[0])+',"session_id":'+json.dumps(values[1])+',"session_key":"alias"}'


@pytest.mark.parametrize('reverse', [False, True])
def test_duplicate_identity_cannot_hide_alias_from_either_side(retained, owner, reverse):
    r = retained
    raw = alias(r.sid, reverse=reverse)
    row = dict(scope='',session_key='alias',entry_json=raw,updated_at=1)
    with closing(sqlite3.connect(':memory:')) as conn:
        assert conn.execute("SELECT json_extract(?, '$.session_id')", (raw,)).fetchone()[0] == ('foreign' if reverse else r.sid)
    with pytest.raises(PersistenceError): origin_routing.select([row], r.sid, r.route)
    owner.state['authority']['routing'].append(row)
    with pytest.raises(PersistenceError): publication.publish(r, owner)


@pytest.mark.parametrize('reverse', [False, True])
def test_preopened_source_writer_cannot_insert_duplicate_alias(retained, reverse):
    r = retained
    with closing(sqlite3.connect(r.local.path)) as conn:
        source.freeze(r)
        with pytest.raises(sqlite3.IntegrityError, match='retained origin'):
            conn.execute("INSERT INTO gateway_routing VALUES('', 'alias', ?, 1)", (alias(r.sid,reverse=reverse),))
        conn.rollback()


def test_ambiguous_source_alias_prevents_freeze(retained):
    r = retained
    r.local.write(lambda conn: conn.execute("INSERT INTO gateway_routing VALUES('', 'alias', ?, 1)", (alias(r.sid,reverse=True),)))
    with pytest.raises(PersistenceError): source.freeze(r)


@pytest.mark.parametrize('raw', ['not-json','null','[]','{"session_id":"unrelated"}'])
def test_unrelated_opaque_routes_do_not_block_publication(retained, owner, raw):
    r = retained
    row = dict(scope='',session_key='unrelated',entry_json=raw,updated_at=1)
    owner.state['authority']['routing'].append(row)
    assert row in publication.publish(r,owner).graph.authority['routing']


@pytest.mark.parametrize('damage', ['missing','chat_id','user_id','platform','chat_type','profile'])
def test_embedded_origin_must_agree_before_source_freeze(retained, damage):
    r = retained
    receipt = json.loads(r.raw)
    if damage == 'missing':
        receipt['entry'].pop('origin')
    else:
        receipt['entry']['origin'][damage] = 'foreign'
    r.local.write(lambda conn: conn.execute('UPDATE state_meta SET value=? WHERE key=?',
        (json.dumps(receipt),source.POLICY_PREFIX+r.sid)))
    with pytest.raises(PersistenceError): source.freeze(r)


def test_nul_terminated_alias_is_seen_by_selector_and_source_fence(retained):
    r = retained
    raw = json.dumps(dict(session_id=r.sid,session_key='alias')) + '\x00ignored'
    with closing(sqlite3.connect(':memory:')) as c:
        assert c.execute('SELECT json_valid(?)', (raw,)).fetchone()[0] == 1
    row = dict(scope='',session_key='alias',entry_json=raw,updated_at=1)
    with pytest.raises(PersistenceError): origin_routing.select([row],r.sid,r.route)
    source.freeze(r)
    with closing(sqlite3.connect(r.local.path)) as c:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO gateway_routing VALUES('', 'alias', ?, 1)", (raw,))


def test_unrelated_title_equal_to_sid_remains_writable(retained):
    r = retained
    source.freeze(r)
    raw = json.dumps(dict(session_id='other',session_key='other',title=r.sid))
    r.local.write(lambda c: c.execute("INSERT INTO gateway_routing VALUES('', 'other', ?, 1)", (raw,)))
    assert source.source.read(r.local,r.owner,r.sid,7)


def test_main_named_profile_uses_decoded_route_namespace(retained):
    r = retained
    receipt = json.loads(r.raw)
    receipt['route'] = receipt['entry']['session_key'] = 'agent:main~:local:'+r.sid
    receipt['entry']['origin']['profile'] = 'main'
    assert source.source.binding_identity(source.source.binding_record(receipt))['user_id'] == 'u'


def test_absent_retained_route_refuses_source_freeze(retained):
    r = retained
    r.local.write(lambda c: c.execute('DELETE FROM gateway_routing'))
    with pytest.raises(PersistenceError): source.freeze(r)
