"""Whole public picker/workspace consumers on one original owner cut."""
import copy
import json
from dataclasses import replace

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.core.errors import PersistenceError
from persistence.sqlite.conversation._store.messages import _encode_content
from session_rules.turns import MODEL_ONLY_DISPLAY_METADATA_KEY, SUMMARY_PREFIX, _SUMMARY_END_MARKER
from tests.persistence.aurora import test_catalog_listing_physical as listing

cp = listing.cp
loopback_only = listing.loopback_only
PATH = '/v1/coordination/runtime/sessions/listing/v2/metadata/page'
KINDS = ('normal', 'empty', 'hidden', 'archived', 'branch', 'pin', 'inactive', 'compacted',
         'failed', 'model_only', 'string_zero', 'duplicate_meta', 'nul_meta', 'malformed_meta',
         'empty_blob', 'structured', 'pure_handoff', 'carrier', 'tool_handoff', 'cutoff',
         'exact_eight', 'id_not_time', 'long_reply', 'no_display_index')


def checked(call, *args):
    try:
        return call(*args)
    except PersistenceError as exc:
        # An implemented public read must produce the oracle value. Converting
        # a refusal into an assertion keeps BASE behavioral RED distinct from
        # setup/import errors; the independent refusal tests require refusal.
        assert False, f'Public operation refused its admitted original cut: {exc}'


def database(kind):
    conn = listing.database('normal')
    conn.execute("UPDATE sessions SET cwd='/work/sub',git_repo_root=NULL,git_branch='topic',pinned=1 WHERE id='old'")
    if kind == 'empty':
        conn.execute('DELETE FROM messages'); conn.execute('DELETE FROM sessions')
        return conn
    conn.execute("INSERT INTO messages(session_id,role,content,timestamp,active,compacted) VALUES('old','assistant','first reply',1700000040.,1,0)")
    conn.execute("INSERT INTO messages(session_id,role,content,timestamp,active,compacted) VALUES('old','assistant','newest reply',1700000030.,1,0)")
    if kind in ('hidden', 'failed'):
        conn.execute('UPDATE messages SET display_kind=? WHERE id=(SELECT MAX(id) FROM messages)',
                     ('hidden' if kind == 'hidden' else 'failed_turn',))
    if kind in ('inactive', 'compacted'):
        conn.execute('UPDATE messages SET active=0,compacted=? WHERE id=(SELECT MAX(id) FROM messages)', (int(kind == 'compacted'),))
    if kind in ('model_only', 'string_zero', 'duplicate_meta', 'nul_meta', 'malformed_meta'):
        key = MODEL_ONLY_DISPLAY_METADATA_KEY
        raw = {'model_only':json.dumps({key:True}), 'string_zero':json.dumps({key:'0'}),
               'duplicate_meta':'{"'+key+'":0,"'+key+'":1}',
               'nul_meta':json.dumps({key:1})+'\x00ignored', 'malformed_meta':'{bad'}[kind]
        conn.execute('UPDATE messages SET display_metadata=? WHERE id=(SELECT MAX(id) FROM messages)', (raw,))
    if kind == 'empty_blob':
        conn.execute('UPDATE messages SET content=? WHERE id=(SELECT MAX(id) FROM messages)', (b'',))
    if kind == 'structured':
        conn.execute('UPDATE messages SET content=? WHERE id=(SELECT MAX(id) FROM messages)',
                     (_encode_content([{'type':'text','text':'structured reply'},{'type':'image_url','image_url':{'url':'ignored'}}]),))
    if kind in ('pure_handoff', 'carrier', 'tool_handoff'):
        body = SUMMARY_PREFIX+'retained context'
        if kind == 'carrier': body += _SUMMARY_END_MARKER+'wrapped reply'
        conn.execute('UPDATE messages SET content=?,_compressed_summary=1,tool_calls=? WHERE id=(SELECT MAX(id) FROM messages)',
                     (body, '[{"id":"call","type":"function","function":{"name":"x","arguments":"{}"}}]' if kind == 'tool_handoff' else None))
    if kind in ('cutoff', 'exact_eight'):
        for i in range(8 if kind == 'cutoff' else 7):
            conn.execute("INSERT INTO messages(session_id,role,content,timestamp,active,_compressed_summary) VALUES('old','assistant',?,1700000050.,1,1)",
                         (SUMMARY_PREFIX+'context'+str(i),))
    if kind == 'id_not_time':
        conn.execute("UPDATE messages SET timestamp=1700001000. WHERE content='first reply'")
    if kind == 'long_reply':
        conn.execute('UPDATE messages SET content=? WHERE id=(SELECT MAX(id) FROM messages)', ('x'*450+'\nend',))
    if kind == 'no_display_index':
        conn.execute('UPDATE messages SET display_identity=NULL,display_order=NULL')
    if kind == 'branch': conn.execute("UPDATE sessions SET git_branch=NULL,pinned=0 WHERE id='old'")
    if kind == 'pin': conn.execute("UPDATE sessions SET pinned=-2 WHERE id='old'")
    if kind == 'archived': conn.execute('UPDATE sessions SET hidden=1,archived=1')
    return conn


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('roots,segments,replies', [
    (['old','new'],['old','other'],['old','new']),
    (['missing','old','old'],['missing','new','old'],['missing','old','old']),
    ([],[],[]), ([],['old'],[]), ([],[],['old']), (['old'],[],[]),
])
def test_public_picker_is_one_readonly_original_cut(cp,kind,roots,segments,replies):
    with database(kind) as conn:
        cp.value=listing.wire(conn)
        expected=listing.helpers.original(conn).picker_session_facts(roots,segments,replies)
    before=copy.deepcopy(cp.value)
    assert checked(AuroraSessions(cp.ctx).picker_session_facts,roots,segments,replies)==expected
    assert cp.value==before
    assert cp.requests[0][0] == PATH
    assert all(body['session_id'] in set(segments) | set(replies) for _, body in cp.requests[1:])
    assert all(path.endswith('/messages/page') for path, _ in cp.requests[1:])
    assert not cp.ctx.scope.profile_dir.exists()


WORKSPACES = ('/work','/work/','/work\\','/WORK','/work%_','/wörk','/WÖRK','/work\x00tail','')
LOCATIONS = ((None,'/work'),(None,'/work/sub'),(None,'/work\\sub'),(None,'/work-sibling'),
    ('','/work/sub'),('/elsewhere','/work/sub'),('/work','/elsewhere'),('/work/','/work/sub'),
    (None,'/WORK/sub'),(None,'/work%_/sub'),(None,'/workAA/sub'),(None,'/wörk/sub'),
    (None,b'/work/sub'),(b'','/work/sub'),(None,'/work\x00tail'),(None,None))


@pytest.mark.parametrize('workspace',WORKSPACES)
@pytest.mark.parametrize('root,cwd',LOCATIONS)
def test_public_workspace_preserves_sql_identity_and_like(cp,workspace,root,cwd):
    with database('normal') as conn:
        conn.execute('UPDATE sessions SET git_repo_root=?,cwd=? WHERE id=?',(root,cwd,'old'))
        cp.value=listing.wire(conn)
        expected=listing.helpers.original(conn).sessions_in_workspace(['old','old','new','missing'],workspace)
    assert checked(AuroraSessions(cp.ctx).sessions_in_workspace,['old','old','new','missing'],workspace)==expected
    assert len(cp.requests)==1 and cp.requests[0][0]==PATH


@pytest.mark.parametrize('verb',['picker','workspace'])
@pytest.mark.parametrize('damage',['digest','shape','unknown','unready','owner'])
def test_public_refusal_never_empty_fallback_or_reread(cp,verb,damage):
    with database('normal') as conn: cp.value=listing.wire(conn)
    if damage in ('digest', 'shape'):
        def corrupt(value):
            if damage == 'digest': value['version'] = 3
            else: value['sessions'][0]['session']['cwd'] = ['integer', '01']
        cp.damage = corrupt
    else: cp.reply=(0 if damage=='unknown' else 409,dict(detail=dict(reason='storage_unavailable')))
    refused=False
    try:
        repo=AuroraSessions(cp.ctx)
        repo.picker_session_facts(['old'],['old'],['old']) if verb=='picker' else repo.sessions_in_workspace(['old'],'/work')
    except PersistenceError: refused=True
    assert refused, 'CP refusal must not become a plausible empty picker/workspace answer'
    assert len(cp.requests)==1 and not cp.ctx.scope.profile_dir.exists()


def test_both_operations_observe_fresh_whole_cut(cp):
    with database('normal') as conn:
        cp.value=listing.wire(conn)
        first=listing.helpers.original(conn).picker_session_facts(['old'],['old'],['old'])
        conn.execute("UPDATE sessions SET cwd='/fresh',git_branch='fresh' WHERE id='old'")
        conn.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES('old','assistant','fresh',1700000080.)")
        newer=listing.wire(conn)
        second=listing.helpers.original(conn).picker_session_facts(['old'],['old'],['old'])
    repo=AuroraSessions(cp.ctx)
    assert checked(repo.picker_session_facts,['old'],['old'],['old'])==first
    cp.value=newer
    assert checked(repo.picker_session_facts,['old'],['old'],['old'])==second
    assert len(cp.requests)==4


@pytest.mark.parametrize('verb',['picker','workspace'])
def test_real_dead_cp_has_no_sqlite_or_local_fallback(cp,verb):
    transport=listing.transport.AuroraTransport(client=listing.transport.ControlPlaneClient('http://127.0.0.1:4',token='fixture'))
    try:
        repo=AuroraSessions(replace(cp.ctx,transport=transport,read_only=True))
        refused=False
        try:
            repo.picker_session_facts(['old'],['old'],['old']) if verb=='picker' else repo.sessions_in_workspace(['old'],'/work')
        except PersistenceError: refused=True
        assert refused
        assert not cp.ctx.scope.profile_dir.exists() and not cp.requests
    finally: transport.close()


def test_readonly_handle_can_read_without_repair_or_clock_changes(cp):
    with database('no_display_index') as conn:
        cp.value=listing.wire(conn)
        expected=listing.helpers.original(conn).picker_session_facts(['old'],['old'],['old'])
    assert checked(AuroraSessions(replace(cp.ctx,read_only=True)).picker_session_facts,['old'],['old'],['old'])==expected
    assert len(cp.requests)==2
