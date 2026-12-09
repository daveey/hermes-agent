"""Terminal replay and media reads carry server-side selectors on every page."""
import pytest

from persistence import ProfileScope
from persistence.aurora._admissions import AuroraAdmissions
from persistence.aurora._base import Context
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from tests.persistence.aurora import test_gateway_remote_repos as remote
from tests.persistence.aurora.test_runtime_physical import Wire

remote_plane = remote.remote_plane


def row(seq, *, payload=None, principal='p', request='r', status='terminal'):
    return dict(seq=seq, admission_id=f'a{seq}', request_id=request, principal_id=principal,
                session_id='s', payload=payload or {}, intent='queue', status=status,
                owner_epoch=1, generation=1, profile_name='work')


def page(rows, more=False):
    return dict(admissions=rows, has_more=more, next_after_seq=rows[-1]['seq'] if more else None)


def repo(tmp_path, wire, physical):
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=tmp_path, name='work'), True,
                  coordination_owner=Owner('a'*32, str(tmp_path)) if physical else None)
    return AuroraAdmissions(ctx)


def veto_scan(*args, **kwargs):
    raise AssertionError('Selective reads must never call the runtime pending scanner')


@pytest.mark.parametrize('physical', [False, True])
@pytest.mark.parametrize('selectors', [dict(request_id='r'), dict(principal_id='p'),
                                      dict(request_id='r', principal_id='p'), dict(request_id='')])
def test_identity_selectors_survive_pagination(tmp_path, monkeypatch, physical, selectors):
    first = row(2, request=selectors.get('request_id', 'r'))
    last = row(9, request=selectors.get('request_id', 'r'), status='queued')
    wire = Wire([page([first], True), page([last])])
    admissions = repo(tmp_path, wire, physical)
    monkeypatch.setattr(admissions, '_list_runtime_raw', veto_scan)
    result = admissions.match(**selectors, include_retired=True)
    assert [r.admission_id for r in result] == ['a2', 'a9']
    assert result[0].status.value == 'terminal'
    for index, (method, path, kwargs) in enumerate(wire.calls):
        assert method == ('POST' if physical else 'GET')
        assert path == ('/v1/coordination/runtime/admissions/read' if physical else '/v1/runtime/admissions')
        sent = kwargs['body' if physical else 'query']
        assert sent == {**(dict(install_id='a'*32, profile_home=str(tmp_path)) if physical
                          else dict(profile_name='work')), 'limit': 500, **selectors,
                        **({'after_seq': 2} if index else {})}


@pytest.mark.parametrize('physical', [False, True])
def test_settled_media_requests_only_terminal_media_on_every_page(tmp_path, monkeypatch, physical):
    attachment, native = {'path': '/fixture/a'}, {'path': '/fixture/n'}
    wire = Wire([page([row(3, payload={'attachments_v1': {'media': [attachment, None]}})], True),
                 page([row(7, payload={'native_text_v1': {'media': [native]}})])])
    admissions = repo(tmp_path, wire, physical)
    monkeypatch.setattr(admissions, '_list_runtime_raw', veto_scan)
    assert admissions.settled_media() == [(attachment,), (native,)]
    for index, (_, _, kwargs) in enumerate(wire.calls):
        sent = kwargs['body' if physical else 'query']
        assert sent['statuses'] == (['terminal'] if physical else 'terminal')
        assert sent['has_media'] == (True if physical else 'true')
        assert sent.get('after_seq') == (3 if index else None)
        if physical:
            assert sent['install_id'] == 'a'*32 and sent['profile_home'] == str(tmp_path)
        else:
            assert sent['profile_name'] == 'work'


@pytest.mark.parametrize('physical', [False, True])
def test_unscoped_match_refuses_without_transport(tmp_path, physical):
    wire = Wire([])
    with pytest.raises(ValueError, match='selector'):
        repo(tmp_path, wire, physical).match()
    assert wire.calls == []


def test_terminal_identity_loopback_excludes_other_requests_and_profiles(remote_plane, no_sqlite, monkeypatch):
    state, repos, _ro = remote_plane
    state.admission_page_size = 1
    state.admissions = [row(1, request='other'), row(2), row(3, principal='other'), row(4),
                        {**row(5), 'profile_name': 'foreign'}]
    monkeypatch.setattr(repos.admissions, '_list_runtime_raw', veto_scan)
    assert [r.admission_id for r in repos.admissions.match(request_id='r', principal_id='p')] == ['a2', 'a4']
    calls = [c for c in state.calls if c[1] == '/v1/runtime/admissions']
    assert len(calls) == 2
    assert all(c[2]['request_id'] == 'r' and c[2]['principal_id'] == 'p' for c in calls)
    assert calls[1][2]['after_seq'] == '2'
