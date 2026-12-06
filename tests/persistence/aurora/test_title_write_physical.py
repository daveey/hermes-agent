"""Whole public title operations against original SQLite, then HTTP with SQLite veto."""
import copy
from dataclasses import replace

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.conversation.sessions import TitleSource
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_session_flags_physical as fixtures

loopback_only = fixtures.loopback_only
flag_cp = fixtures.cp
WRITE = '/v1/coordination/runtime/sessions/titles/replace'


@pytest.fixture
def cp(monkeypatch, request):
    monkeypatch.setattr(fixtures, 'WRITE', WRITE)
    return request.getfixturevalue('flag_cp')


def action(repo, operation, title, source, sid='root'):
    if operation == 'title':return repo.set_title(sid, title)
    if operation == 'auto':return repo.set_auto_title(sid, title, source=source)
    if operation == 'source':return repo.set_title_source(sid, source)
    return repo.retitle_canonical_bot_chat(sid, title)


def outcome(repo, operation, title, source, sid='root'):
    try:return action(repo, operation, title, source, sid)
    except (PersistenceError, ValueError) as exc:return type(exc)


def seed(conn, kind):
    if kind == 'untitled':return
    title = 'Bot Chat' if kind in ('bot', 'visible_bot', 'retired') else 'Old'
    conn.execute("UPDATE sessions SET title=?,title_source='derived',hidden=? WHERE id='root'", (title, int(kind=='bot')))
    if kind == 'user':conn.execute("UPDATE sessions SET title_source='user' WHERE id='root'")
    if kind == 'empty_title':conn.execute("UPDATE sessions SET title='',title_source='user' WHERE id='root'")
    if kind in ('occupied', 'ghost', 'hidden_ghost', 'ancestor', 'branch', 'retired', 'recoverable'):
        conn.execute("UPDATE sessions SET title='New',title_source='llm' WHERE id='other'")
    if kind in ('ghost', 'hidden_ghost'):
        conn.execute("DELETE FROM messages WHERE session_id='other'")
        conn.execute("UPDATE sessions SET message_count=0,ended_at=20,hidden=? WHERE id='other'", (int(kind=='hidden_ghost'),))
    if kind in ('ancestor', 'branch'):
        conn.execute("UPDATE sessions SET end_reason='compression' WHERE id='other'")
        conn.execute("UPDATE sessions SET parent_session_id='other',model_config=? WHERE id='root'", ('{"_branched_from":"other"}' if kind=='branch' else '{}',))
    if kind in ('retired', 'recoverable'):
        conn.execute("UPDATE sessions SET title=NULL WHERE id='root'")
        conn.execute("UPDATE sessions SET title='Bot Chat',archived=1,auto_archived=0,end_reason=? WHERE id='other'", ('session_reset' if kind=='retired' else 'agent_close',))


@pytest.mark.parametrize('kind', ['untitled','bot','visible_bot','user','empty_title','occupied','ghost','hidden_ghost','ancestor','branch','retired','recoverable'])
@pytest.mark.parametrize('operation,source', [('title',TitleSource.USER),('auto',TitleSource.DERIVED),('auto',TitleSource.LLM),('source',TitleSource.LLM),('retitle',TitleSource.USER)])
@pytest.mark.parametrize('title', ['New','Bot Chat','',None,' A\x00\u200b B\n '])
def test_public_titles_match_complete_original_transaction(cp, kind, operation, source, title):
    with fixtures.helpers.database() as conn:
        seed(conn,kind);cp.sessions[:],cp.messages[:]=fixtures.helpers.rows(conn)
        expected=outcome(fixtures.public(conn),operation,title,source)
        after=fixtures.helpers.rows(conn)
    actual=outcome(cp.repo,operation,title,source)
    assert actual==expected and (cp.sessions,cp.messages)==after
    assert cp.sequence==19 and cp.workers=={k:[] for k in cp.workers}
    assert not [p for p,b in cp.requests if not p.startswith('/v1/coordination/')]


@pytest.mark.parametrize('operation', ['title','auto','source','retitle'])
@pytest.mark.parametrize('reason', ['storage_unavailable','owner_mismatch','stale_epoch'])
def test_read_refusals_do_not_become_absence_or_local_fallback(cp, operation, reason):
    cp.read_reply=409,dict(detail=dict(reason=reason))
    refused=False
    try:action(cp.repo,operation,'New',TitleSource.LLM)
    except PersistenceError:refused=True
    assert refused and cp.commits==0


@pytest.mark.parametrize('reply',[(0,{}),(500,{}),(200,b'bad'),(200,{'revisions':{}}),(409,{'detail':{'reason':'storage_unavailable'}})])
def test_unknown_write_is_not_reread_or_replayed(cp, reply):
    cp.reply=reply
    refused=False
    try:cp.repo.set_title('root','New')
    except PersistenceError:refused=True
    assert refused and cp.commits==1 and sum(p==fixtures.READ for p,b in cp.requests)==1 and sum(p==WRITE for p,b in cp.requests)==1


def test_readonly_owner_and_proven_conflict(cp):
    refused=False
    try:AuroraSessions(replace(cp.ctx,read_only=True)).set_title('root','New')
    except PersistenceError:refused=True
    assert refused and not cp.requests
    from persistence.aurora.coordination_cp.title_write import change
    with pytest.raises(PersistenceError):change(replace(cp.ctx,coordination_owner=None),'root','title','New')
    assert not cp.requests
    cp.conflicts=1
    assert cp.repo.set_title('root','New')
    assert cp.commits==1 and sum(p==fixtures.READ for p,b in cp.requests)==2


def test_missing_and_identical_rows_do_not_publish(cp):
    for operation in ('title','auto','source','retitle'):
        assert not action(cp.repo,operation,'New',TitleSource.LLM,'missing')
    assert cp.commits==0
    assert cp.repo.set_title('root',None)
    assert cp.commits==0


def test_ancestor_title_transfer_keeps_provenance_and_protected_domains(cp):
    with fixtures.helpers.database() as conn:
        seed(conn,'ancestor');cp.sessions[:],cp.messages[:]=fixtures.helpers.rows(conn)
    original=copy.deepcopy(cp.sessions)
    assert cp.repo.set_title('root','New')
    assert cp.commits==1
    other=next(r for r in cp.sessions if r['id']=='other')
    old=next(r for r in original if r['id']=='other')
    assert other==old|dict(title=None)

@pytest.mark.parametrize('operation', ['title','auto','source','retitle'])
def test_dead_cp_public_mutations_do_not_touch_sqlite(cp,operation):
    from hermes_cli.control_plane import ControlPlaneClient
    from persistence.aurora._transport import AuroraTransport
    transport=AuroraTransport(client=ControlPlaneClient('http://127.0.0.1:4',token='fixture'))
    try:
        with pytest.raises(PersistenceError):
            action(AuroraSessions(replace(cp.ctx,transport=transport)),operation,'New',TitleSource.LLM)
        assert not cp.requests and cp.commits==0
    finally:transport.close()


@pytest.mark.parametrize('title', [b'raw\x00title', '', 'Bot Chat'])
@pytest.mark.parametrize('source', [TitleSource.USER,TitleSource.LLM])
def test_provenance_only_preserves_title_storage_class(cp,title,source):
    with fixtures.helpers.database() as conn:
        conn.execute("UPDATE sessions SET title=?,title_source='derived' WHERE id='root'",(title,))
        cp.sessions[:],cp.messages[:]=fixtures.helpers.rows(conn)
        expected=fixtures.public(conn).set_title_source('root',source)
        after=fixtures.helpers.rows(conn)
    assert cp.repo.set_title_source('root',source)==expected
    assert (cp.sessions,cp.messages)==after


def test_automatic_clear_carries_requested_provenance_to_cp(cp):
    with fixtures.helpers.database() as conn:
        conn.execute("UPDATE sessions SET title='Old',title_source='derived' WHERE id='root'")
        cp.sessions[:],cp.messages[:]=fixtures.helpers.rows(conn)
        expected=fixtures.public(conn).set_auto_title('root',None,source=TitleSource.LLM)
        after=fixtures.helpers.rows(conn)
    assert cp.repo.set_auto_title('root',None,source=TitleSource.LLM)==expected
    assert (cp.sessions,cp.messages)==after
    writes=[body for path,body in cp.requests if path==WRITE]
    assert len(writes)==1 and writes[0].get('auto_source')=='llm'


@pytest.mark.parametrize('prior_source', [None, 'derived', 'llm', 'user', 'unknown', 7])
@pytest.mark.parametrize('source', [TitleSource.DERIVED, TitleSource.LLM])
@pytest.mark.parametrize('title', [None, '', 'New'])
def test_automatic_title_rank_matches_pre_provenance_original(cp, prior_source, source, title):
    with fixtures.helpers.database() as conn:
        conn.execute("UPDATE sessions SET title='Old',title_source=? WHERE id='root'", (prior_source,))
        cp.sessions[:],cp.messages[:]=fixtures.helpers.rows(conn)
        expected=fixtures.public(conn).set_auto_title('root',title,source=source)
        after=fixtures.helpers.rows(conn)
    assert cp.repo.set_auto_title('root',title,source=source)==expected
    assert (cp.sessions,cp.messages)==after
    if prior_source is None:
        assert not expected and cp.commits==0
