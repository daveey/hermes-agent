"""Disjoint runtime observations; no original fallback or unknown-write replay."""
import copy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from persistence.aurora._messages import AuroraMessages
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.aurora.coordination_cp.typed_legacy_runtime import PROVENANCE, ENDPOINT, observe
from persistence.core.errors import PersistenceError, StoreUnavailable


@pytest.fixture
def ctx():
    owner = Owner('a'*32, '/fixture/home')
    row = dict(id='root', source='desktop', started_at='2026-12-04T07:19:33.953913+00:00', ended_at=None,
               coordination_install_id=owner.install_id, coordination_profile_home=owner.profile_home,
               metadata={'_cp_legacy_projection': dict(version=1, install_id=owner.install_id,
                         provenance=PROVENANCE, representation='typed_legacy'),
                         'session_key': 'route', 'chat_id': 'root', 'user_id': 'owner'})
    envelope = dict(representation='typed_legacy', provenance=PROVENANCE, exact_originals_available=False,
                    session=row, messages_endpoint=ENDPOINT)
    ack = dict(representation='typed_legacy', exact_originals_available=False, message_id_namespace='cp',
               message_id=17, deduplicated=False)
    transport = Mock()
    transport.request.side_effect = lambda method, path, **kw: copy.deepcopy(envelope if path.endswith('/records/read') else ack)
    return SimpleNamespace(coordination_owner=owner, transport=transport, require_writable=Mock(),
                           flush_usage_for_read=Mock(), envelope=envelope, ack=ack)


def note(repo, **extra):
    return repo.append_claimed_completion_note('root', 'admit', 'result', 'note', {'completion_note': ['id']},
                    **(dict(epoch=605, generation=29, claimed_session_id='root') | extra))


def test_labelled_observation_and_claimed_note(ctx, monkeypatch):
    monkeypatch.setattr(AuroraSessions, 'get', lambda *a: pytest.fail('exact hydration used'))
    observation = AuroraSessions(ctx).runtime_observation('root')
    assert observation is not None
    assert observation.representation == 'typed_legacy' and observation.exact_originals_available is False
    assert observation.record.chat_id == 'root' and observation.record.session_key == 'route'
    ack = note(AuroraMessages(ctx))
    assert ack['message_id_namespace'] == 'cp' and ack['message_id'] == 17
    args, kwargs = ctx.transport.request.call_args
    assert args == ('POST', '/v1/coordination/runtime/sessions/typed-legacy/completion-note/append')
    assert kwargs['body'] == ctx.coordination_owner.wire() | dict(session_id='root', admission_id='admit',
        content='result', display_kind='note', display_metadata={'completion_note':['id']}, epoch=605, generation=29)


@pytest.mark.parametrize('damage', ['provenance','originals','endpoint','owner','session','marker','order','time','ended','identity'])
def test_malformed_projection_never_writes(ctx, damage):
    v, row = ctx.envelope, ctx.envelope['session']
    if damage == 'provenance': v['provenance'] = 'source_original'
    if damage == 'originals': v['exact_originals_available'] = True
    if damage == 'endpoint': v['messages_endpoint'] = '/other'
    if damage == 'owner': row['coordination_install_id'] = 'b'*32
    if damage == 'session': row['id'] = 'other'
    if damage == 'marker': row['metadata'].pop('_cp_legacy_projection')
    if damage == 'order': row['source_row_order'] = 1
    if damage == 'time': row['started_at'] = 'not-time'
    if damage == 'ended': row.pop('ended_at')
    if damage == 'identity': row['metadata']['user_id'] = 7
    with pytest.raises(PersistenceError): note(AuroraMessages(ctx))
    assert ctx.transport.request.call_count == 1


@pytest.mark.parametrize('extra', [dict(epoch=True),dict(generation=0),dict(claimed_session_id='tip')])
def test_claim_custody_required_before_note_post(ctx, extra):
    with pytest.raises(PersistenceError): note(AuroraMessages(ctx), **extra)
    assert ctx.transport.request.call_count == 1


@pytest.mark.parametrize('damage', ['namespace','originals','id','deduplicated'])
def test_bad_ack_is_unknown_not_retry(ctx, damage):
    if damage == 'namespace': ctx.ack['message_id_namespace'] = 'sqlite'
    if damage == 'originals': ctx.ack['exact_originals_available'] = True
    if damage == 'id': ctx.ack['message_id'] = True
    if damage == 'deduplicated': ctx.ack['deduplicated'] = 0
    with pytest.raises(PersistenceError): note(AuroraMessages(ctx))
    assert ctx.transport.request.call_count == 2


def test_unknown_post_and_refused_read_never_replay(ctx):
    calls = []
    def request(method, path, **kw):
        calls.append(path)
        if path.endswith('/records/read'): return copy.deepcopy(ctx.envelope)
        raise StoreUnavailable('lost ACK')
    ctx.transport.request.side_effect = request
    with pytest.raises(StoreUnavailable): note(AuroraMessages(ctx))
    assert len(calls) == 2
    ctx.transport.request.side_effect = StoreUnavailable('read refused')
    with pytest.raises(StoreUnavailable): note(AuroraMessages(ctx))
    assert ctx.transport.request.call_count == 3


def test_exact_envelope_selects_existing_strict_note(ctx, monkeypatch):
    ctx.transport.request.side_effect = None
    ctx.transport.request.return_value = dict(sessions=[],messages=[],receipts=[],routing=[])
    existing = Mock(return_value=123)
    monkeypatch.setattr(AuroraMessages, 'append_completion_note', existing)
    assert note(AuroraMessages(ctx)) == 123
    assert existing.call_count == 1 and ctx.transport.request.call_count == 1
    assert observe(ctx, 'absent') is None


def test_read_only_refuses_before_network(ctx):
    ctx.require_writable.side_effect = StoreUnavailable('read-only')
    with pytest.raises(StoreUnavailable): note(AuroraMessages(ctx))
    ctx.transport.request.assert_not_called()


@pytest.mark.asyncio
async def test_gateway_claimed_note_dispatch_carries_authority_and_claim(ctx, monkeypatch):
    from gateway.session_completion_notes import note_if_unviewed
    from gateway import session_runtime_workers, session_viewer_close

    async def tracked(authority, write):
        return write()
    monkeypatch.setattr(session_runtime_workers, 'tracked_write', tracked)
    monkeypatch.setattr(session_viewer_close, '_physical_target', lambda *args: 'root')
    live = SimpleNamespace(subscribers={}, unattended_wakes=0, route='route')
    authority = SimpleNamespace(sessions={'root':live}, epoch=605, pending_results={},
                               persistence=SimpleNamespace(messages=AuroraMessages(ctx)), runner=SimpleNamespace())
    row = dict(target_session_id='root', admission_id='admit', generation=29, payload=dict(text='result',
               local_automation_v1={'identity':'["watch_match","proc","event"]'}))
    assert await note_if_unviewed(authority, SimpleNamespace(session_id='root'), row) == ''
    body = ctx.transport.request.call_args.kwargs['body']
    assert body['epoch'] == 605 and body['generation'] == 29 and body['session_id'] == 'root'
    assert authority.pending_results['admit']['result']['final_response'] == ''


def test_gateway_closed_decision_uses_labelled_projection(ctx, monkeypatch):
    from gateway.session_completion_notes import _closed_by_user
    from gateway import session_viewer_close
    from agent.subagents import background

    monkeypatch.setattr(background, 'refused_for_session', lambda *args: False)
    monkeypatch.setattr(session_viewer_close, '_physical_target', lambda *args: 'root')
    ctx.envelope['session']['ended_at'] = '2026-12-05T00:00:00+00:00'
    ctx.envelope['session']['metadata']['end_reason'] = 'user_exit'
    monkeypatch.setattr(AuroraSessions, 'get', lambda *args: pytest.fail('strict hydration used'))
    authority = SimpleNamespace(profile_id='default', pending_closes={},
                               persistence=SimpleNamespace(sessions=AuroraSessions(ctx)))
    assert _closed_by_user(authority, 'root') is True
