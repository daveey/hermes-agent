"""Detached startup consumes the already-filtered queued target scan."""
from types import SimpleNamespace


def test_detached_recovery_does_not_rescan_admissions(monkeypatch):
    from gateway.session_detached import recover_detached_sessions

    # Native startup already obtained queued targets off-loop. An extra scalar
    # admission read here stalls the owner loop on each remote-backed target.
    authority = SimpleNamespace(sessions={}, profile_id='default')
    restored = []
    monkeypatch.setattr('gateway.session_persistence.authority_persistence',
                        lambda authority: (_ for _ in ()).throw(AssertionError('on-loop admission read')))
    monkeypatch.setattr('gateway.session_route_recovery.restore_routed_session',
                        lambda authority, sid: restored.append(sid))
    assert recover_detached_sessions(authority, {'queued-b', 'queued-a'}) == []
    assert restored == ['queued-a', 'queued-b']


def test_detached_recovery_schedules_only_detached_unmounted_targets(monkeypatch):
    from gateway.session_detached import recover_detached_sessions

    scheduled = []
    authority = SimpleNamespace(sessions={'mounted': SimpleNamespace(detached=True)},
                                profile_id='default', _schedule=scheduled.append)

    def restore(authority, sid):
        authority.sessions[sid] = SimpleNamespace(detached=sid == 'detached')
        return authority.sessions[sid]

    monkeypatch.setattr('gateway.session_route_recovery.restore_routed_session', restore)
    assert recover_detached_sessions(authority, {'mounted', 'current', 'detached'}) == ['detached']
    assert [ref.session_id for ref in scheduled] == ['detached']
