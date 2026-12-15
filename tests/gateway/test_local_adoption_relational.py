"""Compression preparation honors the relational receipt's qualified read path."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway import session_local_adoption as adoption
from gateway import session_local_recovery as recovery
from persistence.core.errors import AuthorityRefusal


@pytest.mark.parametrize('on_loop,catch_up', [(False, True), (True, True), (False, False)])
def test_warm_relational_restore_joins_existing_adoption_custody(monkeypatch, on_loop, catch_up):
    from persistence.authority.bindings import SessionBinding
    binding = SessionBinding(profile_id='home', principal_id='owner', request_id='request',
        session_id='root', route='route', entry={'session_id': 'root'}, policy={}, lineage=('root',))

    class Bindings:
        def relational_compression_due(self, sid, *, epoch):
            assert (sid, epoch) == ('root', 7)
            return binding

    authority = SimpleNamespace(epoch=7, persistence=SimpleNamespace(bindings=Bindings()))
    prepared = ({'current': 'child'}, None, None, None, None)
    prepare = Mock(return_value=prepared)
    monkeypatch.setattr(recovery, '_relational_preparation', prepare)
    monkeypatch.setattr(adoption, 'on_owner_loop', lambda: on_loop)
    write, schedule = Mock(), Mock()
    monkeypatch.setattr(adoption, '_adopt', write)
    monkeypatch.setattr(adoption, 'schedule_adoption', schedule)
    if on_loop or not catch_up:
        with pytest.raises(recovery._CatchUpPending):
            recovery.prepare_local_session(authority, 'root', catch_up=catch_up)
        write.assert_not_called()
        assert schedule.call_count == int(on_loop and catch_up)
        prepare.assert_not_called()
    else:
        assert recovery.prepare_local_session(authority, 'root') == prepared
        write.assert_called_once()
        assert write.call_args.args[:2] == (authority, 'root')
        schedule.assert_not_called()


@pytest.mark.asyncio
async def test_relational_prepass_uses_prepared_receipt_without_exact_rehydration(monkeypatch):
    from gateway import session_persistence
    monkeypatch.setattr(session_persistence, 'authority_persistence', lambda _: SimpleNamespace(bindings=SimpleNamespace()))
    authority = SimpleNamespace()
    prepared = ({'_relational_receipt': 'retained'}, None, None, None, None)
    prepare = Mock(return_value=prepared)
    monkeypatch.setattr(recovery, '_relational_preparation', prepare)
    monkeypatch.setattr(recovery, 'owned_receipt', Mock(side_effect=AssertionError('exact hydration')))
    monkeypatch.setattr(adoption, '_adopt', Mock(side_effect=AssertionError('compression write')))
    assert await adoption.adopt_before_restore(authority, 'root', tracked=False) is True
    prepare.assert_called_once_with(authority, 'root')


def test_prepass_preserves_nonrelational_compression_and_relational_refusals(monkeypatch):
    from gateway import session_persistence

    authority = SimpleNamespace()
    receipt = dict(profile_id='home', principal_id='owner', request_id='request',
                   session_id='root', route='route', entry={}, policy={})
    prepare = Mock(return_value=None)
    owned = Mock(return_value=(receipt, None, None, None))
    bindings = SimpleNamespace(compression_adoptable=Mock(return_value=True))
    monkeypatch.setattr(recovery, '_relational_preparation', prepare)
    monkeypatch.setattr(recovery, 'owned_receipt', owned)
    monkeypatch.setattr(session_persistence, 'authority_persistence', lambda _: SimpleNamespace(bindings=bindings))
    assert adoption._due(authority, 'root') is receipt
    bindings.compression_adoptable.assert_called_once_with(adoption._binding(receipt))
    bindings.compression_adoptable.return_value = False
    assert adoption._due(authority, 'root') is None
    prepare.side_effect = AuthorityRefusal('unknown_execution')
    with pytest.raises(AuthorityRefusal, match='unknown_execution'):
        adoption._due(authority, 'root')
    assert owned.call_count == 2
    prepare.side_effect = ValueError('route mismatch')
    assert adoption._due(authority, 'root') is None
    assert owned.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['storage_unavailable', 'unknown_execution'])
async def test_restore_prepass_refusal_commits_nothing_and_never_raises(monkeypatch, reason):
    """A first session.* RPC (archive) on an un-restored session must reach its handler: the
    prepass refusal used to escape dispatch as an untyped request_failed."""
    from gateway import session_persistence
    monkeypatch.setattr(session_persistence, 'authority_persistence', lambda _: SimpleNamespace(bindings=SimpleNamespace()))
    monkeypatch.setattr(recovery, '_relational_preparation', Mock(side_effect=AuthorityRefusal(reason)))
    monkeypatch.setattr(adoption, '_adopt', Mock(side_effect=AssertionError('compression write')))
    assert await adoption.adopt_before_restore(SimpleNamespace(), 'root', tracked=False) is False


@pytest.mark.asyncio
@pytest.mark.parametrize('damage', [None, 'route', 'unknown'])
async def test_batch_qualifies_real_relational_receipts(monkeypatch, damage):
    import json
    from dataclasses import asdict

    from gateway.session import build_session_key
    from gateway.session_policy import LocalSessionPolicy
    from persistence.aurora._sessions import AuroraSessions
    from persistence.aurora.coordination_cp.relational_bindings import RelationalBindings
    from persistence.aurora.coordination_cp.relational_receipts import PREFIX
    from persistence.aurora.coordination_cp.transaction import Owner
    from persistence.aurora.coordination_cp.typed_legacy_runtime import PROVENANCE
    from persistence.authority.bindings import local_session_id

    home = '/fixture/home'
    sid = local_session_id(home, 'owner', 'request')
    route = 'agent:main:local:dm:' + sid
    policy = asdict(LocalSessionPolicy(source='cli', platform='cli', cwd='/fixture', model='fixture',
        toolsets=(), config_json='{}', request_json='{}', terminal_json='{"TERMINAL_CWD":"/fixture"}'))
    raw = json.dumps(dict(profile_id=home, principal_id='owner', request_id='request',
        session_id=sid, route='foreign' if damage == 'route' else route, lineage=[sid],
        entry=dict(session_id=sid, session_key=route, created_at='2026-01-01T00:00:00',
            updated_at='2026-01-01T00:00:00', origin=dict(platform='local', chat_id=sid, user_id='owner')),
        policy=policy))
    owner = Owner('a' * 32, home)
    row = dict(id=sid, profile_name='default', source='cli', parent_session_id=None, runtime_revision=1,
        started_at='2026-01-01T00:00:00+00:00', ended_at=None,
        coordination_install_id=owner.install_id, coordination_profile_home=home,
        metadata=dict(session_key=route, chat_id=sid, user_id='owner', _cp_legacy_projection=dict(
            version=1, install_id=owner.install_id, provenance=PROVENANCE, representation='typed_legacy')))
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        assert method in ('GET', 'POST')
        if path == PREFIX:
            return {'items': [{'session_id': sid, 'receipt': raw}], 'next_cursor': None}
        if path == PREFIX + '/' + sid:
            return {'receipt': raw}
        if path == PREFIX + '/' + sid + '/adoption/read':
            return {'source': {'receipt': raw, 'adopted_lineage': None, 'sessions': [row]}, 'cut': 'a' * 64}
        assert method == 'GET' and path == '/v1/sessions/' + sid
        assert kwargs['query'] == {'profile_name': 'default'}
        return dict(session=row, lineage_ids=[sid])

    ctx = SimpleNamespace(profile='default', coordination_owner=owner, transport=SimpleNamespace(request=request))
    transaction = SimpleNamespace(client=SimpleNamespace(owner=owner), ensure_open=lambda **kw: None)
    bindings = RelationalBindings(transaction, ctx)
    admissions = SimpleNamespace(list=lambda **kw: [SimpleNamespace(status='unknown')] if damage == 'unknown' else [])
    authority = SimpleNamespace(epoch=7, persistence=SimpleNamespace(bindings=bindings, admissions=admissions),
        runner=SimpleNamespace(session_store=SimpleNamespace(_generate_session_key=build_session_key)))
    monkeypatch.setattr(AuroraSessions, 'get', Mock(side_effect=AssertionError('exact hydration')))
    monkeypatch.setattr(adoption, '_adopt', Mock(side_effect=AssertionError('compression write')))
    if damage is None:
        prepared = recovery._relational_preparation(authority, sid)
        assert prepared[0]['_relational_typed'] is True
        assert prepared[0]['_relational_receipt'] == raw
        assert prepared[4].model == 'fixture'
        calls.clear()
    await adoption.adopt_local_compressions(authority)
    startup_calls = calls.copy()
    if damage == 'unknown':
        # Boot stays available for recovery, but does not resolve or replay the
        # admission. The normal restore preparation must still refuse it.
        with pytest.raises(AuthorityRefusal, match='unknown_execution'):
            recovery._relational_preparation(authority, sid)
        assert admissions.list()[0].status == 'unknown'
    expected = [PREFIX, PREFIX + '/' + sid, PREFIX + '/' + sid + '/adoption/read']
    if damage != 'route':
        expected += [PREFIX + '/' + sid, '/v1/sessions/' + sid]
    assert [path for _, path, _ in startup_calls] == expected
