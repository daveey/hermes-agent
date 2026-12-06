"""Physical configuration public callers: no detached reads, SQLite or replay."""
import json

import pytest

from persistence.aurora._base import Context
from persistence.aurora._sessions import AuroraSessions
from persistence.conversation.sessions import ReplaceSessionConfig, RuntimeLock
from persistence.core.errors import AuthorityRefusal, PersistenceError, StoreUnavailable
from tests.persistence.aurora import test_session_lifecycle_physical as helpers

caller = helpers.caller


def invoke(sessions, op):
    if op == 'replace':
        return sessions.replace_session_config('session', ReplaceSessionConfig(model_config={'z':1,'a':'\x00'},model='new'))
    if op == 'patch':
        return sessions.patch_model_config('session', {'k':1,'drop':None})
    if op == 'model':
        return sessions.update_model('session','next','provider',base_url='url',api_mode='mode')
    if op == 'lock':
        return sessions.set_runtime_lock('session', RuntimeLock(model='locked',provider='p'))
    return sessions.set_yolo('session',True)


@pytest.fixture
def config_caller(caller):
    sessions, transport=caller
    transport.reply={'updated':True,'session_id':'session'}
    return sessions,transport


@pytest.mark.parametrize('operation',['replace','patch','model','lock','yolo'])
def test_public_configuration_carries_owner_epoch_and_no_detached_session_read(config_caller,operation):
    sessions,transport=config_caller
    assert invoke(sessions,operation) is None
    assert [p for _,p,_ in transport.calls]==['/v1/coordination/runtime/latest','/v1/sessions/session/config-state']
    body=transport.calls[1][2]['body']
    assert body['physical_owner']=={'install_id':'a'*32,'profile_home':'/fixture','epoch':7}
    assert body['operation']==('patch' if operation=='yolo' else operation)
    if operation=='replace':
        assert body['config_json']==json.dumps({'z':1,'a':'\x00'}) and body['model']=='new'
    if operation=='model':
        assert body | {} == {'physical_owner':body['physical_owner'],'operation':'model','model':'next','provider':'provider','base_url':'url','api_mode':'mode'}
    if operation=='lock':
        lock=json.loads(body['config_json'])
        assert lock['model']=='locked' and lock['provider']=='p' and isinstance(lock['updated_at'],float)
    if operation=='yolo':
        assert json.loads(body['config_json'])=={'yolo_mode':True}


@pytest.mark.parametrize('operation',['replace','patch','model','lock','yolo'])
@pytest.mark.parametrize('stage',['latest','config-state'])
def test_unknown_cp_outcome_never_retries_or_falls_back(config_caller,operation,stage):
    sessions,transport=config_caller
    transport.failure='/v1/coordination/runtime/latest' if stage=='latest' else '/v1/sessions/session/config-state'
    with pytest.raises(StoreUnavailable): invoke(sessions,operation)
    assert len(transport.calls)==(1 if stage=='latest' else 2)


@pytest.mark.parametrize('operation',['replace','patch','model','lock','yolo'])
def test_readonly_configuration_refuses_before_transport(config_caller,operation):
    sessions,transport=config_caller
    ctx=Context(transport,sessions._ctx.scope,True,coordination_owner=sessions._ctx.coordination_owner)
    with pytest.raises(PersistenceError): invoke(AuroraSessions(ctx),operation)
    assert transport.calls==[]


@pytest.mark.parametrize('ack',[None,{},dict(updated=1,session_id='session'),dict(updated=True,session_id=None),dict(updated=False,session_id='foreign'),dict(updated=True,session_id='session',extra=1)])
def test_malformed_ack_is_unknown_and_never_replayed(config_caller,ack):
    sessions,transport=config_caller
    transport.reply=ack
    error=None
    try: invoke(sessions,'patch')
    except PersistenceError as exc: error=exc
    assert error is not None
    assert len(transport.calls)==2


def test_missing_epoch_does_not_allocate_or_write(config_caller):
    sessions,transport=config_caller
    transport.epoch=None
    with pytest.raises(AuthorityRefusal): invoke(sessions,'model')
    assert len(transport.calls)==1


def test_empty_patch_makes_no_http_calls(config_caller):
    sessions,transport=config_caller
    sessions.patch_model_config('session',{})
    assert transport.calls==[]
