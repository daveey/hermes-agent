"""Real public rich get over joined physical source, with runtime SQLite veto."""
import copy
import sqlite3
from dataclasses import replace

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation._store.core import _session_row_dict
from persistence.conversation.session_records import session_record
from tests.persistence.aurora import test_session_records_physical as original
from tests.persistence.aurora.test_binding_original_cells import tagged

source_cp = original.cp
_SQLITE = original._SQLITE
PATH = '/v1/coordination/runtime/sessions/original-cells/records/hydrated/read'
_wire = original.wire


@pytest.fixture
def cp(source_cp, monkeypatch):
    monkeypatch.setattr(original,'PATH',PATH)
    source_cp.prompts=[]
    monkeypatch.setattr(original,'wire',lambda rows: _wire(rows) | dict(prompts=source_cp.prompts,prompt_revision=0))
    return source_cp


def prompt(order, key, body):
    return dict(source_row_order=order, hash=tagged(key), prompt=tagged(body))


def oracle(cp, item, bodies):
    # Independent original SQL join, not the candidate reducer. Storage classes
    # are read back BEFORE packing the physical wire; TEXT affinity belongs to
    # SQLite storage, not an inferred normalization of source envelopes.
    with _SQLITE(':memory:') as conn:
        conn.row_factory=sqlite3.Row
        columns=[key for key in original.COLUMNS]
        conn.execute('CREATE TABLE sessions('+','.join('"'+key+'"'+(' TEXT PRIMARY KEY' if key=='id' else '') for key in columns)+')')
        conn.execute('CREATE TABLE system_prompts(hash TEXT PRIMARY KEY,prompt TEXT)')
        conn.execute('INSERT INTO sessions VALUES('+','.join('?' for _ in columns)+')',tuple(item[key] for key in columns))
        conn.executemany('INSERT INTO system_prompts VALUES(?,?)',bodies)
        source=dict(conn.execute('SELECT rowid AS source_row_order,* FROM sessions').fetchone())
        cp.rows=[source]
        cp.prompts=[prompt(row['rowid'],row['hash'],row['prompt']) for row in conn.execute('SELECT rowid,* FROM system_prompts')]
        row=conn.execute('SELECT s.*,COALESCE(sp.prompt,s.system_prompt) AS _system_prompt_resolved,'
            'COALESCE(tp.prompt,s.tool_names) AS _tool_names_resolved FROM sessions s '
            'LEFT JOIN system_prompts sp ON sp.hash=s.system_prompt_hash '
            'LEFT JOIN system_prompts tp ON tp.hash=s.tool_names WHERE s.id=?',('sid',)).fetchone()
        return session_record(_session_row_dict(row))


def observed(repo, sid='sid'):
    try:
        return repo.get(sid)
    except PersistenceError as exc:
        return exc


@pytest.mark.parametrize('bodies', [[], [('hash','original prompt')], [('hash','')], [('hash',None)],
    [('hash','nul\x00🌊')], [('hash',b'\xff\x00')], [('unused','retained history'),('hash','original')],
    [('hash','{"x":1,"x":2}')], [(None,'unmatchable'),(None,'also unmatchable')]])
@pytest.mark.parametrize('inline', [None,'inline prompt'])
def test_get_preserves_coalesce_body_semantics_and_literal_cells(cp,bodies,inline):
    expected=oracle(cp,original.row('sid',system_prompt_hash='hash',system_prompt=inline),bodies)
    assert observed(AuroraSessions(cp.ctx))==expected
    assert cp.requests==[(PATH,dict(install_id='b'*32,profile_home=str(cp.ctx.scope.profile_dir),session_id='sid'))]


@pytest.mark.parametrize('body', ['["tools"]','{"version":1,"tools":[{"name":"x"}]}','["a","a"]','null','{bad','',None,b'\xff'])
def test_tool_names_resolve_from_same_physical_table_not_hash_or_metadata(cp,body):
    expected=oracle(cp,original.row('sid',system_prompt_hash='prompt-hash',system_prompt='inline',tool_names='tools-hash'),
                    [('prompt-hash','prompt body'),('tools-hash',body)])
    assert observed(AuroraSessions(cp.ctx))==expected
    assert len(cp.requests)==1


@pytest.mark.parametrize('changes', [dict(model_config='{"_reset_from":"old","_branched_from":"other"}'),
    dict(model_config='{"_delegate_from":"old","_delegate_from":"new"}'),dict(model_config='{broken',origin_json='{broken'),
    dict(source=b'cli',created_source=None,tool_call_count=None,input_tokens='0003',last_read_at='bad'),
    dict(runtime_revision='12',runtime_generation=4,transcript_revision=5,prompt_cache_clock='literal'),
    dict(profile_name='foreign-label',transport_profile='transport',title_source='user',title='nul\x00🌊'),
    dict(started_at=None,ended_at='not an epoch'),dict(started_at=-1.,ended_at=-2.),
    dict(git_metadata_generation='7',compression_fallback_streak='2',rewind_count='3',archived='0')])
def test_get_reuses_exact_full_record_converter_without_projected_normalization(cp,changes):
    expected=oracle(cp,original.row('sid',**changes),[])
    assert observed(AuroraSessions(cp.ctx))==expected
    assert len(cp.requests)==1


@pytest.mark.parametrize('key', [None,b'blob-key','nul\x00key','12',''])
def test_source_join_key_storage_class_and_null_semantics_match_original(cp,key):
    expected=oracle(cp,original.row('sid',system_prompt_hash=key,tool_names=key),[(key,'["same source"]')])
    assert observed(AuroraSessions(cp.ctx))==expected


def test_read_only_handle_exact_id_fresh_prompt_revision_and_absence(cp):
    oracle(cp,original.row('sid',system_prompt_hash='hash'),[('hash','one')])
    repo=AuroraSessions(replace(cp.ctx,read_only=True))
    assert repo.get('sid').system_prompt=='one'
    cp.prompts=[prompt(1,'hash','two')]
    assert repo.get('sid').system_prompt=='two'
    assert repo.get('si') is None
    cp.rows=[]
    assert repo.get('sid') is None
    assert len(cp.requests)==4


@pytest.mark.parametrize('damage', ['missing_prompts','extra','revision_bool','revision_negative','revision_large',
    'prompts_type','prompts_limit','row_extra','order_bool','order_large','duplicate_order','duplicate_hash',
    'scalar_bad','scalar_noncanonical','session_bad','no_records'])
def test_incomplete_or_malformed_joined_source_never_falls_back(cp,damage):
    cp.prompts=[prompt(1,'hash','body')]
    value=_wire(cp.rows) | dict(prompts=copy.deepcopy(cp.prompts),prompt_revision=0)
    changes={
        'missing_prompts': lambda: value.pop('prompts'),
        'extra': lambda: value.update(extra=None),
        'revision_bool': lambda: value.update(prompt_revision=True),
        'revision_negative': lambda: value.update(prompt_revision=-1),
        'revision_large': lambda: value.update(prompt_revision=2**63),
        'prompts_type': lambda: value.update(prompts=None),
        'prompts_limit': lambda: value.update(prompts=value['prompts']*10001),
        'row_extra': lambda: value['prompts'][0].update(extra=0),
        'order_bool': lambda: value['prompts'][0].update(source_row_order=True),
        'order_large': lambda: value['prompts'][0].update(source_row_order=2**63),
        'duplicate_order': lambda: value['prompts'].append(prompt(1,'other','body')),
        'duplicate_hash': lambda: value['prompts'].append(prompt(2,'hash','other body')),
        'scalar_bad': lambda: value['prompts'][0].update(prompt=['bad','body']),
        'scalar_noncanonical': lambda: value['prompts'][0].update(hash=['integer','01']),
        'session_bad': lambda: value['sessions'][0].pop('tool_names'),
        'no_records': lambda: value.update(sessions=None),
    }
    changes[damage]()
    cp.override=value
    result=observed(AuroraSessions(cp.ctx))
    assert isinstance(result,PersistenceError),result
    assert len(cp.requests)==1


@pytest.mark.parametrize('status,reason', [(409,'storage_unavailable'),(409,'owner_mismatch'),(500,'unknown'),(0,'disconnect')])
def test_remote_refusal_unknown_outcome_never_replays_or_uses_projection(cp,status,reason):
    cp.reply=(status,dict(detail=dict(reason=reason)))
    result=observed(AuroraSessions(cp.ctx))
    assert isinstance(result,PersistenceError)
    body = dict(install_id='b'*32,profile_home=str(cp.ctx.scope.profile_dir),session_id='sid')
    expected = [(PATH, body)]
    if (status, reason) == (409, 'storage_unavailable'):
        expected.append((PATH.removesuffix('read')+'pages/read', body))
    assert cp.requests == expected
