"""A restored routing hint never grants cross-home admission or lineage access."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.profile_routing import ProfileRouteRejected
from gateway.run_restored_delivery import resume_admission_held
from gateway.session import SessionEntry
from gateway.session_authorities import SessionAuthorities
from persistence.core.errors import AuthorityRefusal
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source


def setup_owner(tmp_path):
    runner, adapter = make_restart_runner()
    root, secondary = tmp_path / 'root', tmp_path / 'secondary'
    runner.session_authorities = SessionAuthorities(root, multiplexed=True)
    calls = []
    for home in (root, secondary):
        def owns(sid, home=home):
            calls.append(('owns', home, sid))
            return True
        def logical(sid, home=home):
            calls.append(('lineage', home, sid))
            return sid
        def pending(*, session_ids, home=home):
            calls.append(('pending', home, session_ids))
            return False
        store = SimpleNamespace(sessions=SimpleNamespace(owns_session=owns),
            admissions=SimpleNamespace(has_pending=pending), bindings=SimpleNamespace(lineage_owner=lambda sid: sid))
        authority = SimpleNamespace(profile_id=str(home), persistence=store, logical_owner=logical)
        runner.session_authorities.add(home, authority)
    runner._resolve_profile_home_for_source = lambda source: secondary
    return runner, adapter, root, secondary, calls


def test_only_runtime_owner_is_queried(tmp_path):
    runner, _, _root, home, calls = setup_owner(tmp_path)
    entry = SimpleNamespace(session_id='sid')
    assert resume_admission_held(runner, entry, make_restart_source()) is False
    assert calls == [('owns', home, 'sid'), ('lineage', home, 'sid'), ('pending', home, ('sid', 'sid'))]
    authority = runner.session_authorities.for_home(home)
    authority.persistence.admissions.has_pending = lambda **kw: True
    assert resume_admission_held(runner, entry, make_restart_source()) is True


@pytest.mark.parametrize('negative', ['absent', 'foreign', 'retiring', 'unserved', 'starting', 'rejected'])
def test_unknown_or_unserved_never_reads_lineage_or_admissions(tmp_path, negative):
    runner, _, _root, home, calls = setup_owner(tmp_path)
    authority = runner.session_authorities.for_home(home)
    def absent():
        authority.persistence.sessions.owns_session = lambda sid: False
    def foreign():
        def refuse(sid):
            raise AuthorityRefusal('owner_mismatch')
        authority.persistence.sessions.owns_session = refuse
    def retiring():
        authority.retiring = True
    def unserved():
        runner.session_authorities.remove(home)
    def starting():
        unserved()
        runner.session_authorities.add(home, None)
    def rejected():
        def rejected(source):
            raise ProfileRouteRejected('missing', 'missing')
        runner._resolve_profile_home_for_source = rejected
    dict(absent=absent, foreign=foreign, retiring=retiring, unserved=unserved,
         starting=starting, rejected=rejected)[negative]()
    assert resume_admission_held(runner, SimpleNamespace(session_id='sid'), make_restart_source()) is True
    assert calls == []


@pytest.mark.parametrize('stage,reason', [('membership', 'storage_unavailable'), ('lineage', 'owner_mismatch'),
                                        ('admissions', 'owner_mismatch')])
def test_refusal_is_not_a_blanket_exception_suppressor(tmp_path, stage, reason):
    runner, _, _, home, _ = setup_owner(tmp_path)
    authority = runner.session_authorities.for_home(home)
    def refuse(*args, **kwargs):
        raise AuthorityRefusal(reason)
    if stage == 'membership':
        authority.persistence.sessions.owns_session = refuse
    elif stage == 'lineage':
        authority.logical_owner = refuse
    else:
        authority.persistence.admissions.has_pending = refuse
    with pytest.raises(AuthorityRefusal, match=reason):
        resume_admission_held(runner, SimpleNamespace(session_id='sid'), make_restart_source())


@pytest.mark.asyncio
async def test_actual_runner_discards_stale_before_any_physical_read(tmp_path):
    runner, adapter, _, _, calls = setup_owner(tmp_path)
    now = datetime.now()
    source = make_restart_source()
    entry = SessionEntry(session_key='agent:main:telegram:dm:old', session_id='old',
        created_at=now, updated_at=now, origin=source, resume_pending=True,
        resume_reason='restart_timeout', last_resume_marked_at=now-timedelta(days=3))
    runner.session_store._entries = {entry.session_key: entry}
    adapter.handle_message = AsyncMock()
    assert runner._schedule_resume_pending_sessions() == 0
    assert calls == []
    assert entry.resume_pending is True
    adapter.handle_message.assert_not_called()


def test_only_absence_of_canonical_service_keeps_legacy_behavior(tmp_path):
    runner, _ = make_restart_runner()
    assert resume_admission_held(runner, SimpleNamespace(session_id='sid'), make_restart_source()) is False
    runner.session_authorities = SessionAuthorities(tmp_path, multiplexed=True)
    runner.session_authorities.add(tmp_path, None)
    assert resume_admission_held(runner, SimpleNamespace(session_id='sid'), make_restart_source()) is True


def test_single_authority_without_registry_is_still_owner_fenced(tmp_path):
    runner, _, root, home, calls = setup_owner(tmp_path)
    authority = runner.session_authorities.for_home(home)
    authority.persistence.scope = SimpleNamespace(profile_dir=home.resolve())
    runner.session_authority = authority
    del runner.session_authorities
    assert resume_admission_held(runner, SimpleNamespace(session_id='sid'), make_restart_source()) is False
    assert calls[0] == ('owns', home, 'sid')
    calls.clear()
    runner._resolve_profile_home_for_source = lambda source: root
    assert resume_admission_held(runner, SimpleNamespace(session_id='sid'), make_restart_source()) is True
    assert calls == []
