"""The supported skill-scaffold catalogue consumer must not be an empty stub."""
import copy
from dataclasses import replace

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.core.errors import PersistenceError
from persistence.sqlite.conversation._store.rules import SKILL_SCAFFOLD_SQL_LIKE, AUTO_LOAD_SCAFFOLD_SQL_LIKE
from tests.persistence.aurora import test_catalog_listing_physical as listing

cp=listing.cp
loopback_only=listing.loopback_only
PATH=listing.PATH
KINDS=('skill','auto','empty','no_title','empty_title','no_user','first_ordinary','hidden','inactive',
       'null_content','blob','invalid_utf8','nul_before','nul_after','ascii_case','unicode_case',
       'timestamp_order','timestamp_tie','archive','title_blob','blob_timestamp','bad_start','start_tie')


def database(kind):
    conn=listing.database('normal')
    conn.execute('DELETE FROM messages')
    conn.execute("UPDATE sessions SET title='generated title'")
    prefix=SKILL_SCAFFOLD_SQL_LIKE[:-1]
    content=prefix+'"work" skill. Expanded context.'
    if kind=='auto': content=AUTO_LOAD_SCAFFOLD_SQL_LIKE[:-1]+'work" skill is auto-loaded. context'
    if kind=='empty': conn.execute('DELETE FROM sessions'); return conn
    if kind=='no_title': conn.execute('UPDATE sessions SET title=NULL')
    if kind=='empty_title': conn.execute("UPDATE sessions SET title=''")
    if kind=='archive': conn.execute('UPDATE sessions SET hidden=1,archived=1')
    if kind=='title_blob': conn.execute('UPDATE sessions SET title=?',(b'generated',))
    if kind=='blob': content=content.encode()
    if kind=='invalid_utf8': content=content.encode()+b'\xff'
    if kind=='nul_before': content='\x00'+content
    if kind=='nul_after': content=content+'\x00suffix'
    if kind=='ascii_case': content=content.swapcase()
    if kind=='unicode_case': content=content.replace('IMPORTANT','İMPORTANT')
    if kind=='bad_start': conn.execute("UPDATE sessions SET started_at='not an epoch' WHERE id='old'")
    if kind=='start_tie': conn.execute('UPDATE sessions SET started_at=1700000001.')
    for sid in ('old','new','other'):
        if kind in ('first_ordinary','null_content','timestamp_order','timestamp_tie'):
            stamp=1700000090. if kind=='timestamp_order' else 1700000001.
            conn.execute('INSERT INTO messages(session_id,role,content,timestamp) VALUES(?,?,?,?)',
                         (sid,'user',None if kind=='null_content' else 'ordinary first',stamp))
        conn.execute('INSERT INTO messages(session_id,role,content,timestamp,active,display_kind) VALUES(?,?,?,?,?,?)',
                     (sid,'assistant' if kind=='no_user' else 'user',content,
                      b'7' if kind=='blob_timestamp' else 1700000001.,0 if kind=='inactive' else 1,'hidden' if kind=='hidden' else 'normal'))
    return conn


@pytest.mark.parametrize('kind',KINDS)
@pytest.mark.parametrize('limit',[-1,0,1,2,200])
def test_whole_public_scaffolds_match_original(cp,kind,limit):
    with database(kind) as conn:
        cp.value=listing.wire(conn)
        expected=listing.helpers.original(conn).list_skill_scaffolded_sessions(limit=limit)
    before=copy.deepcopy(cp.value)
    assert AuroraSessions(replace(cp.ctx,read_only=True)).list_skill_scaffolded_sessions(limit=limit)==expected
    from tests.persistence.aurora.listing_wire import METADATA_PATH
    assert cp.requests[0] == (METADATA_PATH,dict(install_id='b'*32,
        profile_home=str(cp.ctx.scope.profile_dir), limit=1000, after=None))
    assert all(path.endswith('/messages/page') and body['session_id'] in {'old', 'new', 'other'}
               for path, body in cp.requests[1:])
    assert cp.value==before and not cp.ctx.scope.profile_dir.exists()


@pytest.mark.parametrize('status',[0,409,500])
@pytest.mark.parametrize('limit',[0,200])
def test_absence_or_unknown_cp_is_not_an_empty_supported_answer(cp,status,limit):
    cp.reply=status,dict(detail=dict(reason='storage_unavailable'))
    refused=False
    try: AuroraSessions(cp.ctx).list_skill_scaffolded_sessions(limit=limit)
    except PersistenceError: refused=True
    assert refused
    assert len(cp.requests)==1 and not cp.ctx.scope.profile_dir.exists()
