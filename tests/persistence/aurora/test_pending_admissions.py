"""Startup's pending cut uses status-filtered, profile-bound keyset pages."""
from persistence.authority.admissions import AdmissionStatus
from tests.persistence.aurora import test_gateway_remote_repos as helpers

remote_plane = helpers.remote_plane


def test_pending_admissions_page_without_loading_settled_history(remote_plane):
    state, repos, _ = remote_plane
    state.sessions['s1'] = helpers._session_wire('s1', 'work')
    state.sessions['s2'] = helpers._session_wire('s2', 'work')
    epoch = repos.runtime.begin_epoch(instance_id='recovery')
    records = []
    for i, sid in enumerate(('s1', 's2', 's1', 's2')):
        row, _ = repos.admissions.admit(epoch=epoch, principal_id='owner', session_id=sid,
                                       request_id=str(i), payload={'text': 'fixture'})
        records.append(row)
    first = repos.admissions.claim(epoch=epoch, session_id='s1')
    repos.admissions.settle(epoch=epoch, admission_id=first.admission_id,
                            generation=first.generation, outcome='completed')
    unknown = repos.admissions.claim(epoch=epoch, session_id='s2')
    repos.admissions.mark_unknown(epoch=epoch, admission_id=unknown.admission_id,
                                  generation=unknown.generation)
    repos.admissions.claim(epoch=epoch, session_id='s1')
    state.admission_page_size = 1
    state.calls.clear()
    pending = repos.admissions.list_pending()
    assert [r.admission_id for r in pending] == [r.admission_id for r in records[1:]]
    assert [r.status for r in pending] == [AdmissionStatus.UNKNOWN, AdmissionStatus.STARTED, AdmissionStatus.QUEUED]
    assert len(state.calls) == 3
    for method, path, query, _ in state.calls:
        assert method == 'GET' and path == '/v1/runtime/admissions'
        assert query['profile_name'] == 'work'
        assert set(query['statuses'].split(',')) == {'queued', 'started', 'unknown'}
    assert [c[2].get('after_seq') for c in state.calls] == [None, str(records[1].seq), str(records[2].seq)]