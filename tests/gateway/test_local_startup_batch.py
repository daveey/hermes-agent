"""Recovery scales by pending pages and bounded receipt readers, never receipt-ledger N+1."""
import asyncio
import threading
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from gateway import session_local_recovery as recovery
from gateway import session_local_startup as startup
from persistence.core.errors import StoreUnavailable
from tests.gateway.test_local_session_orphan_end import _create, _owner


@pytest.mark.asyncio
async def test_pending_cut_is_grouped_without_per_receipt_reads(tmp_path, monkeypatch):
    authority, _ = await _owner(tmp_path, monkeypatch)
    ids = [_create(authority, str(i)).session_id for i in range(4)]
    admissions = authority.persistence.admissions
    expected = {}
    for sid, status in zip(ids, ('queued', 'started', 'unknown', 'terminal')):
        row, _ = admissions.admit(epoch=authority.epoch, principal_id='owner', session_id=sid,
                                  request_id=sid, payload={'text': 'fixture'})
        if status != 'queued':
            claimed = admissions.claim(epoch=authority.epoch, session_id=sid)
            if status == 'unknown':
                admissions.mark_unknown(epoch=authority.epoch, admission_id=row.admission_id,
                                        generation=claimed.generation)
            elif status == 'terminal':
                admissions.settle(epoch=authority.epoch, admission_id=row.admission_id,
                                  generation=claimed.generation, outcome='completed')
        expected[sid] = [] if status == 'terminal' else [row.admission_id]
    calls = []
    original = admissions.list_pending

    def pending():
        calls.append(True)
        return original()

    def forbidden(**kwargs):
        pytest.fail('startup issued a per-session admission list')

    monkeypatch.setattr(admissions, 'list', forbidden)
    monkeypatch.setattr(admissions, 'list_pending', pending)
    prepared, pending_rows, _, _, retry = await asyncio.to_thread(startup._prepare, authority, False)
    assert set(prepared) == set(ids) and retry == []
    assert {sid: [r.admission_id for r in rows] for sid, rows in pending_rows.items()} == expected
    assert calls == [True]


@pytest.mark.asyncio
async def test_receipt_readers_overlap_are_bounded_and_keep_context(monkeypatch):
    scope = ContextVar('recovery_test_profile')
    token = scope.set('secondary-profile')
    entered, release = threading.Event(), threading.Event()
    lock = threading.Lock()
    active = peak = completed = 0
    observed = []
    store = SimpleNamespace(_lock=threading.RLock(), _entries={}, _ensure_loaded_locked=lambda: None)
    authority = SimpleNamespace(runner=SimpleNamespace(session_store=store))
    ids = [str(i) for i in range(24)]
    monkeypatch.setattr(recovery, 'local_receipt_ids', lambda owner: ids)
    persistence = SimpleNamespace(admissions=SimpleNamespace(list_pending=list))
    monkeypatch.setattr(startup, 'authority_persistence', lambda owner, sid=None: persistence)

    def prepare(owner, sid, *, catch_up):
        nonlocal active, peak, completed
        assert catch_up is False
        with lock:
            active += 1
            peak = max(peak, active)
            observed.append(scope.get(None))
            if active == 8:
                entered.set()
        try:
            assert release.wait(5), 'receipt readers did not overlap'
            return {}, None, sid, None, None
        finally:
            with lock:
                active -= 1
                completed += 1

    monkeypatch.setattr(recovery, 'prepare_local_session', prepare)
    task = asyncio.create_task(asyncio.to_thread(startup._prepare, authority, False))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert not task.done()  # all storage preparation is joined before publication
        release.set()
        result = await asyncio.wait_for(task, 10)
        assert set(result[0]) == set(ids)
        assert peak == 8 and active == 0 and completed == len(ids)
        assert observed == ['secondary-profile'] * len(ids)
    finally:
        release.set()
        await task
        scope.reset(token)


@pytest.mark.parametrize('adopted', [False, True])
@pytest.mark.parametrize('relational', [False, True])
def test_pending_cuts_keep_selected_store_shadows_separate(monkeypatch, adopted, relational):
    calls = []

    def persistence(name):
        def pending():
            calls.append(name)
            return [SimpleNamespace(target_session_id=f'{sid}-child' if adopted and relational else sid,
                                    admission_id=f'{name}-{sid}', status='queued')
                    for sid in ('default-a', 'default-b', 'selected-a', 'selected-b')]
        return SimpleNamespace(admissions=SimpleNamespace(list_pending=pending))

    store = SimpleNamespace(_lock=threading.RLock(), _entries={}, _ensure_loaded_locked=lambda: None)
    authority = SimpleNamespace(
        runner=SimpleNamespace(session_store=store), persistence=persistence('default'),
        _selected_routing=SimpleNamespace(selected={'selected-a', 'selected-b'},
                                          persistence=persistence('physical')))
    ids = ['default-a', 'selected-a', 'default-b', 'selected-b']
    monkeypatch.setattr(recovery, 'local_receipt_ids', lambda owner: ids)
    monkeypatch.setattr(recovery, 'prepare_local_session',
                        lambda owner, sid, **kwargs: (
                            {'entry': {'session_id': f'{sid}-child' if adopted else sid},
                             **({'_relational_receipt': '{}'} if relational else {})}, None, sid, None, None))
    prepared, pending, _, _, retry = startup._prepare(authority, False)
    assert set(prepared) == set(ids) and retry == []
    assert {sid: [r.admission_id for r in rows] for sid, rows in pending.items()} == {
        sid: [f'{"physical" if sid.startswith("selected") else "default"}-{sid}'] for sid in ids}
    assert calls == ['default', 'physical']
    assert all(row.target_session_id == (f'{sid}-child' if adopted and relational else sid)
               for sid, rows in pending.items() for row in rows)


@pytest.mark.asyncio
async def test_failed_pending_cut_does_not_publish_empty_backlog(tmp_path, monkeypatch):
    authority, _ = await _owner(tmp_path, monkeypatch)
    sid = _create(authority).session_id
    authority.sessions.clear()

    def unavailable():
        raise StoreUnavailable('pending cut unavailable')

    monkeypatch.setattr(authority.persistence.admissions, 'list_pending', unavailable)
    await startup.recover_local_sessions_async(authority)
    assert sid not in authority.sessions