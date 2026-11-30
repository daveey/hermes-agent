"""Retained startup policy observations never reconstruct environment on GET."""
import asyncio
from types import SimpleNamespace
import threading

import pytest

from hermes_cli import startup_observations as observations


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    value = observations.Registry()
    monkeypatch.setattr(observations, '_registry', value)
    return value


def test_unknown_is_not_disabled_or_proof(registry):
    row = observations.snapshot()
    assert row['state'] == 'observed'
    assert all(r['policy'] is None and r['eligible'] is None for r in row['sites'])
    assert row['binding_coverage'] == 'unobserved'
    assert row['full_provenance'] is False


def test_retained_exact_primitives_detached_and_duplicate_invalidates(registry):
    assert observations.decision('links', True, True)
    snapshot = observations.snapshot()
    snapshot['sites'][2]['policy'] = 'secret'
    assert observations.snapshot()['sites'][2]['policy'] is True
    assert not observations.decision('links', False, False)
    assert observations.snapshot()['reason'] == 'invalid_event'


def test_busy_write_latches_loss_without_waiting_for_registry_lock(registry):
    returned = threading.Event()
    def writer():
        observations.decision('tree', False, False)
        returned.set()
    with registry._lock:
        thread = threading.Thread(target=writer)
        thread.start()
        completed = returned.wait(2)
        busy = observations.snapshot()
    thread.join(2)
    assert completed and not thread.is_alive()
    assert busy['reason'] == 'busy'
    assert observations.snapshot()['reason'] == 'event_loss'
    assert not observations.decision('tree', False, False)


def test_inherited_and_unsupported_refuse_without_touching_lock(registry, monkeypatch):
    monkeypatch.setattr(registry, '_pid', -1)
    with registry._lock:
        assert not observations.decision('links', False, False)
        assert observations.snapshot()['reason'] == 'inherited'
    monkeypatch.setattr(registry, '_pid', observations.os.getpid())
    monkeypatch.setattr(observations.sys, '_is_gil_enabled', lambda: False, raising=False)
    with registry._lock:
        assert not observations.decision('links', False, False)
        assert observations.snapshot()['reason'] == 'unsupported_runtime'


def test_arbitrary_objects_not_compared_or_stringified(registry):
    class Bad:
        def __eq__(self, other): raise AssertionError('compared')
        def __str__(self): raise AssertionError('stringified')
    assert not observations.decision(Bad(), True, True)
    assert observations.snapshot()['reason'] == 'invalid_event'


@pytest.mark.parametrize('api', ['decision', 'evaluate'])
@pytest.mark.parametrize('failure_type', [MemoryError, RuntimeError, SystemExit])
def test_observer_exception_is_private_sticky_loss(registry, monkeypatch, capsys, api, failure_type):
    class PrivateFailure(failure_type):
        def __str__(self):
            raise AssertionError('observer exception must not be formatted')
    def broken_record(*args):
        raise PrivateFailure()
    with monkeypatch.context() as patch:
        patch.setattr(registry, '_record', broken_record)
        if api == 'decision':
            assert observations.decision('links', True, True) is False
        else:
            assert observations.evaluate('links', {}) == (True, True)
    assert observations.snapshot()['reason'] == 'event_loss'
    assert not observations.decision('tree', True, True)
    assert observations.evaluate('board', {}, platform='linux') == (True, True)
    assert observations.snapshot()['reason'] == 'event_loss'
    assert all(row['decision_count'] == 0 for row in observations.snapshot()['sites'])
    captured = capsys.readouterr()
    assert captured.out == captured.err == ''


@pytest.mark.parametrize('api', ['decision', 'evaluate'])
def test_partial_row_failure_releases_lock_but_cannot_certify(registry, api):
    class PartialRow(dict):
        def update(self, *args, **kwargs):
            super().update(*args, **kwargs)
            raise MemoryError('private partial observation')
    registry._rows['links'] = PartialRow(registry._rows['links'])
    if api == 'decision':
        assert observations.decision('links', True, True) is False
    else:
        assert observations.evaluate('links', {}) == (True, True)
    snapshot = observations.snapshot()
    assert snapshot['state'] == 'invalid'
    assert snapshot['reason'] == 'event_loss'
    assert snapshot['full_provenance'] is False
    assert snapshot['binding_coverage'] == snapshot['loaded_closure'] == 'unobserved'
    assert not observations.decision('tree', True, True)


@pytest.mark.parametrize(('api', 'fail_update'), [
    ('decision', None), ('evaluate', None),
    ('decision', 1), ('evaluate', 1), ('evaluate', 2),
])
def test_concurrent_snapshot_after_writer_unlock_cannot_certify_partial_row(
        registry, api, fail_update, capsys):
    class PartialRow(dict):
        updates = 0

        def update(self, *args, **kwargs):
            super().update(*args, **kwargs)
            self.updates += 1
            if self.updates == fail_update:
                raise MemoryError('private partial observation')

    registry._rows['links'] = PartialRow(registry._rows['links'])
    released, proceed = threading.Event(), threading.Event()
    result, failures = [], []

    class PausingLock:
        def __init__(self):
            self.real = threading.Lock()

        def acquire(self, **kwargs):
            return self.real.acquire(**kwargs)

        def release(self):
            self.real.release()
            if threading.current_thread() is worker:
                released.set()
                if not proceed.wait(5):
                    raise AssertionError('reader did not release writer')

    registry._lock = PausingLock()

    def write():
        try:
            if api == 'decision':
                result.append(observations.decision('links', True, True))
            else:
                result.append(observations.evaluate('links', {}))
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=write)
    worker.start()
    try:
        assert released.wait(5)
        # The writer is paused after the real unlock, before outer containment.
        snapshot = observations.snapshot()
        assert snapshot['state'] == ('observed' if fail_update is None else 'invalid')
        assert snapshot['reason'] == (None if fail_update is None else 'event_loss')
    finally:
        proceed.set()
        worker.join(5)
    assert not worker.is_alive()
    assert failures == []
    expected = (fail_update is None) if api == 'decision' else (True, True)
    assert result == [expected]
    assert observations.snapshot()['state'] == snapshot['state']
    if fail_update is not None:
        assert not observations.decision('tree', True, True)
        assert observations.snapshot()['reason'] == 'event_loss'
    captured = capsys.readouterr()
    assert captured.out == captured.err == ''


def test_product_read_and_parse_failures_still_propagate_unchanged(registry):
    failure = MemoryError('product input failure')
    class BadValue:
        def strip(self):
            raise failure
    class BadInput:
        def get(self, *args):
            raise failure
    for mapping in (BadInput(), {'HERMES_FACTS_LINKS': BadValue()}):
        with pytest.raises(MemoryError) as raised:
            observations.evaluate('links', mapping)
        assert raised.value is failure
        assert observations.snapshot()['state'] == 'observed'
        assert all(row['decision_count'] == 0 for row in observations.snapshot()['sites'])


def test_runtime_evidence_includes_retained_snapshot_without_new_selection(registry, monkeypatch):
    from hermes_cli import runtime_evidence
    observations.decision('annotation', False, False)
    monkeypatch.setattr(runtime_evidence, 'ledger_metadata', lambda: {'state': 'unavailable'})
    first = runtime_evidence.runtime_evidence()['startup']
    assert first['sites'][0]['policy'] is False
    monkeypatch.setenv('HERMES_FACTS_ANNOTATION', '1')
    assert runtime_evidence.runtime_evidence()['startup'] == first


@pytest.mark.platforms('linux')
@pytest.mark.parametrize('site', observations.SITES)
@pytest.mark.parametrize('value', ['', ' yes '])
def test_enabled_consumers_record_before_start_effects(registry, monkeypatch, site, value):
    from hermes_cli import (fact_annotation_lifespan, fact_annotation_boot,
                            fact_tree_startup, fact_links_startup, fact_board_startup,
                            sessions_native_startup, sessions_early_boot,
                            kanban_session_activity, proof_home)
    from hermes_cli.web_routers import profiles
    class Selected(Exception): pass
    def stop(*args, **kwargs): raise Selected()
    for name in ('BOARD', 'LINKS', 'SESSIONS', 'ANNOTATION'):
        monkeypatch.setenv('HERMES_FACTS_' + name, value)
    monkeypatch.setattr(fact_annotation_boot, 'prepare', stop)
    monkeypatch.setattr(fact_tree_startup, 'TreeRuntime', stop)
    monkeypatch.setattr(fact_links_startup, 'LinksRuntime', stop)
    monkeypatch.setattr(fact_board_startup, 'BoardRuntime', stop)
    monkeypatch.setattr(kanban_session_activity, '_origin_scope', lambda: 'test-origin')
    monkeypatch.setattr(profiles, '_profile_targets', stop)
    monkeypatch.setattr(proof_home, 'assert_backend_home', stop)
    modules = {'annotation': fact_annotation_lifespan, 'tree': fact_tree_startup,
               'links': fact_links_startup, 'sessions_native': sessions_native_startup}
    async def run():
        async with modules[site].lifespan(SimpleNamespace(state=SimpleNamespace())): pass
    with pytest.raises(Selected):
        if site == 'board':
            fact_board_startup.start(SimpleNamespace())
        elif site == 'sessions_early':
            with sessions_early_boot.early_sessions(headless=True, isolated=False): pass
        else:
            asyncio.run(run())
    rows = {row['site']: row for row in observations.snapshot()['sites']}
    assert {key: rows[site][key] for key in ('site', 'policy', 'eligible', 'decision_count')} == {
        'site': site, 'policy': True, 'eligible': True, 'decision_count': 1}
    assert rows[site]['evaluation_count'] == 1
    assert all(row['decision_count'] == 0 for name, row in rows.items() if name != site)


@pytest.mark.platforms('linux')
def test_real_disabled_startup_consumers_record_each_decision(registry, monkeypatch):
    from hermes_cli import (fact_annotation_lifespan, fact_tree_startup, fact_links_startup,
                            sessions_native_startup, sessions_early_boot, fact_board_startup,
                            kanban_session_activity, kanban_db)
    for name in ('BOARD', 'LINKS', 'SESSIONS', 'ANNOTATION'):
        monkeypatch.setenv('HERMES_FACTS_' + name, '0')
    monkeypatch.setattr(kanban_session_activity, '_origin_scope', lambda: 'test-origin')
    monkeypatch.setattr(kanban_session_activity._links_refresher, 'resume', lambda origin: None)
    monkeypatch.setattr(fact_links_startup, '_runtimes', {})
    monkeypatch.setattr(kanban_db, 'get_current_board', lambda: 'test-board')
    monkeypatch.setattr(kanban_db, 'list_boards', list)
    monkeypatch.setattr(kanban_db, 'kanban_db_path', lambda **kwargs: 'fixture-only')
    api = SimpleNamespace(board_legacy=SimpleNamespace(resume=lambda paths: None),
                          board_prewarm=SimpleNamespace(LegacyLifecycle=lambda api: 'legacy'))
    assert fact_board_startup.start(api) == 'legacy'
    with sessions_early_boot.early_sessions(headless=True, isolated=False) as owner:
        assert owner is None
    async def run():
        app = SimpleNamespace(state=SimpleNamespace())
        async with fact_annotation_lifespan.lifespan(app): pass
        async with fact_tree_startup.lifespan(app): pass
        async with fact_links_startup.lifespan(app): pass
        async with sessions_native_startup.lifespan(app): pass
    asyncio.run(run())
    snapshot = observations.snapshot()
    assert snapshot['state'] == 'observed'
    assert all(row['policy'] is False and row['eligible'] is False for row in snapshot['sites'])
    assert all(row['decision_count'] == 1 for row in snapshot['sites'])
    assert snapshot['binding_coverage'] == 'unobserved'
