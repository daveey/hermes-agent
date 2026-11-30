"""Successor boot carry of the sessions display boot views (t_01a212b89c795145). [daveey]"""
import json
import threading
import time

import pytest

from hermes_cli import sessions_display_carry as carry_mod
from hermes_cli.fact_contract import Fact, Ready, Scope, SourceId
from hermes_cli.fact_store import FactStore, view_key
from hermes_cli.sessions_display_carry import DisplayCarry
from hermes_cli.sessions_fact_routes import selector_for
from hermes_cli.sessions_native_startup import SessionsRuntime
from hermes_cli.web_routers import profiles
from tests.hermes_cli import test_profiles_sidebar_scope as helpers
from tests.waiting import wait_until

profiles_on_disk = helpers.profiles_on_disk

SCOPE = Scope('/home/x/.hermes', 'sessions-display')
VIEWS = [('sessions', {'limit': 20, 'profile': 'all'}), ('sessions_sidebar', {'recents_limit': 20})]


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def captured(name, selector, body, *, observed=1000.0, scope=SCOPE, serial=1):
    key = view_key(scope, name, selector)
    return Fact(key, {'encoded': body}, source_vector=((SourceId(scope, 'sessions.display', 'canonical'), serial),),
                observed_at=observed, valid_until=observed + 60, health='fresh')


def carry(tmp_path, clock, **kwargs):
    kwargs.setdefault('generation', 'gen-a')
    return DisplayCarry(tmp_path, kwargs.pop('scope', SCOPE), kwargs.pop('views', VIEWS), clock=clock, **kwargs)


def body(rows):
    return json.dumps({'sessions': [{'id': row} for row in rows]}).encode()


def test_roundtrip_seeds_ready_views_with_original_validity(tmp_path):
    clock = Clock()
    store = FactStore()
    store.publish([captured(*VIEWS[0], body(['a', 'b'])), captured(*VIEWS[1], b'{"recents":{}}')])
    assert carry(tmp_path, clock).save(store)
    path = carry_mod.carry_path(tmp_path)
    assert path.stat().st_mode & 0o777 == 0o600
    clock.now = 1030.0
    successor = FactStore()
    assert carry(tmp_path, clock).seed(successor) == 2
    view = successor.snapshot(SCOPE).view(*VIEWS[0])
    assert isinstance(view, Ready) and view.encoded == body(['a', 'b'])
    fact = successor.snapshot(SCOPE).get(view_key(SCOPE, *VIEWS[0]))
    assert (fact.observed_at, fact.valid_until, fact.source_vector) == (1000.0, 1060.0, ())


def _bump_version(tmp_path):
    path = carry_mod.carry_path(tmp_path)
    doc = json.loads(path.read_bytes())
    doc['version'] = 2
    path.write_text(json.dumps(doc))


# change -> (successor kwargs, clock "now", file mutation)
_OUTSIDE_CONTRACT = {
    'generation': ({'generation': 'gen-b'}, 1000.0, None),
    'scope': ({'scope': Scope('/home/y/.hermes', 'sessions-display')}, 1000.0, None),
    'expired': ({}, 1060.0, None),  # == valid_until: expired, exactly when the predecessor's fact would be
    'future': ({}, 999.0, None),  # observed after "now": a clock step back is doubt, not freshness
    'selector': ({'views': [('sessions', {'limit': 21, 'profile': 'all'})]}, 1000.0, None),
    'version': ({}, 1000.0, _bump_version),
}


@pytest.mark.parametrize('change', sorted(_OUTSIDE_CONTRACT))
def test_no_carry_outside_contract(tmp_path, change):
    clock = Clock()
    store = FactStore()
    store.publish([captured(*VIEWS[0], body(['a']))])
    assert carry(tmp_path, clock).save(store)
    kwargs, clock.now, mutate = _OUTSIDE_CONTRACT[change]
    if mutate is not None:
        mutate(tmp_path)
    successor = FactStore()
    assert carry(tmp_path, clock, **kwargs).seed(successor) == 0
    assert successor.snapshot(SCOPE).get(view_key(SCOPE, *VIEWS[0])) is None


@pytest.mark.parametrize('content', [b'', b'not json', b'[]', b'{"version": 1}'])
def test_malformed_or_missing_file_is_no_carry(tmp_path, content):
    clock = Clock()
    assert carry(tmp_path, clock).seed(FactStore()) == 0  # missing
    path = carry_mod.carry_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    assert carry(tmp_path, clock).seed(FactStore()) == 0


def test_non_object_body_is_not_seeded(tmp_path):
    clock = Clock()
    store = FactStore()
    store.publish([captured(*VIEWS[0], b'[1, 2]')])
    assert carry(tmp_path, clock).save(store)
    assert carry(tmp_path, clock).seed(FactStore()) == 0


def test_save_skips_seeds_failures_and_throttles(tmp_path):
    clock = Clock()
    owner = carry(tmp_path, clock, min_interval=10)
    store = FactStore()
    seed = Fact(view_key(SCOPE, *VIEWS[0]), {'encoded': body(['seed'])}, observed_at=990.0, valid_until=1050.0,
                health='fresh')
    store.publish([seed])
    assert not owner.save(store)  # a carried seed is never re-carried
    assert not carry_mod.carry_path(tmp_path).exists()
    stale = captured(*VIEWS[0], body(['old']))
    store.publish([Fact(stale.key, stale.value, source_vector=stale.source_vector, observed_at=1000.0,
                        health='stale', error_code='sessions_capture_failed')])
    assert not owner.save(store)  # an unavailable view is never carried
    store.publish([captured(*VIEWS[0], body(['a']))])
    assert owner.save(store)
    store.publish([captured(*VIEWS[0], body(['b']), observed=1005.0, serial=2)])
    clock.now = 1005.0
    assert not owner.save(store)  # inside the write interval
    clock.now = 1011.0
    assert owner.save(store)
    assert not owner.save(store, force=True)  # unchanged since the last write
    doc = json.loads(carry_mod.carry_path(tmp_path).read_bytes())
    assert json.loads(doc['views'][0]['encoded']) == {'sessions': [{'id': 'b'}]}


def test_save_never_raises(tmp_path, monkeypatch):
    clock = Clock()
    store = FactStore()
    store.publish([captured(*VIEWS[0], body(['a']))])
    blocker = tmp_path / 'state'
    blocker.write_text('a file where the state dir should be')
    assert not carry(tmp_path, clock).save(store)


def test_rollback_switch():
    assert carry_mod.enabled({})
    assert carry_mod.enabled({'HERMES_SESSIONS_DISPLAY_CARRY': '1'})
    assert not carry_mod.enabled({'HERMES_SESSIONS_DISPLAY_CARRY': '0'})


class GatedReader:
    """Canonical capture held until released: what a successor's slow first capture looks like."""
    def __init__(self):
        from hermes_cli.sessions_capture_worker import capture
        self.capture, self.release, self.calls = capture, threading.Event(), 0

    def __call__(self, name, selector):
        self.calls += 1
        assert self.release.wait(20)
        return self.capture(name, selector)


@pytest.fixture(autouse=True)
def _checkout_generation(monkeypatch):
    # The real one reads this checkout's .git (outside the test home); one fixed generation stands in.
    monkeypatch.setattr(carry_mod, '_generation', lambda: 'gen-test')


def _seed(profiles_on_disk):
    for name, home in profiles_on_disk.items():
        for i in range(3):
            helpers._seed_session(home, f'{name}-{i}', source='cli')


def test_successor_serves_predecessor_rows_before_its_first_capture(profiles_on_disk, monkeypatch):
    monkeypatch.setattr(profiles, '_SIDEBAR_CACHE_TTL_SECONDS', 0)
    _seed(profiles_on_disk)
    from hermes_cli.sessions_capture_worker import capture
    targets = list(profiles_on_disk.items())
    predecessor = SessionsRuntime(profiles, targets, capture_reader=capture).start()
    selector = selector_for(__import__('inspect').signature(profiles.get_profiles_sessions), (), {})
    try:
        expected = predecessor.store.snapshot(predecessor.scope).view('sessions', selector)
        assert isinstance(expected, Ready)
        path = carry_mod.carry_path(predecessor.scope.install_id)
        assert wait_until(path.exists, timeout=10)
    finally:
        predecessor.close()
    reader = GatedReader()
    successor = SessionsRuntime(profiles, targets, capture_reader=reader)
    successor.start_background()
    try:
        assert wait_until(lambda: successor.ready, timeout=10)  # before any capture of its own returned
        assert successor.carried == 1
        view = successor.store.snapshot(successor.scope).view('sessions', selector)
        assert isinstance(view, Ready) and view.encoded == expected.encoded
        assert json.loads(view.encoded)['sessions']  # real rows
        reader.release.set()
        live = lambda: successor.store.snapshot(successor.scope).get(view_key(successor.scope, 'sessions', selector))
        assert wait_until(lambda: live().source_vector != (), timeout=10)  # the first capture replaced it
    finally:
        reader.release.set()
        successor.close()


def test_successor_without_carry_stays_pending(profiles_on_disk, monkeypatch):
    monkeypatch.setattr(profiles, '_SIDEBAR_CACHE_TTL_SECONDS', 0)
    _seed(profiles_on_disk)
    from hermes_cli.sessions_capture_worker import capture
    targets = list(profiles_on_disk.items())
    SessionsRuntime(profiles, targets, capture_reader=capture).start().close()
    monkeypatch.setenv('HERMES_SESSIONS_DISPLAY_CARRY', '0')
    reader = GatedReader()
    successor = SessionsRuntime(profiles, targets, capture_reader=reader)
    successor.start_background()
    try:
        assert wait_until(lambda: reader.calls >= 1, timeout=10)
        # The capture is held: readiness can only come from a carry, and there is none.
        assert not successor.ready and successor.carried == 0  # honest pending until its own capture
        reader.release.set()
        assert wait_until(lambda: successor.ready, timeout=10)
    finally:
        reader.release.set()
        successor.close()


class GatedBatchReader(GatedReader):
    def capture_many(self, views):
        self.calls += 1
        assert self.release.wait(20)
        return [self.capture(name, selector) for name, selector in views]


def _boot_selectors():
    import inspect
    default = selector_for(inspect.signature(profiles.get_profiles_sessions), (), {})
    sidebar = selector_for(inspect.signature(profiles.get_profiles_sessions_sidebar), (), {})
    return carry_mod.boot_views(default, sidebar)


@pytest.mark.parametrize('deferred', [False, True])
def test_legacy_owner_feeds_successor_batch_views(profiles_on_disk, monkeypatch, deferred):
    """The hub shape: a legacy (HERMES_FACTS_SESSIONS=0) predecessor, a native successor."""
    monkeypatch.setattr(profiles, '_SIDEBAR_CACHE_TTL_SECONDS', 0)
    _seed(profiles_on_disk)
    targets = list(profiles_on_disk.items())
    home = targets[0][1]
    scope = Scope(str(home), 'sessions-display')
    _default, listed, sidebar = _boot_selectors()
    path = carry_mod.carry_path(home)
    profiles.get_profiles_sessions(**listed[1])
    assert not path.exists()  # no installed writer (a capture child, a CLI caller): never written
    writer = (carry_mod.install_legacy_writer(resolve_home=lambda: home) if deferred
              else carry_mod.install_legacy_writer(home, scope))
    try:
        assert profiles.get_profiles_sessions(**{**listed[1], 'limit': 7}) and not path.exists()  # not a boot view
        legacy_list = profiles.get_profiles_sessions(**listed[1])
        assert path.exists()
        monkeypatch.setattr(writer.carry() if deferred else writer, '_last_write', None)  # the next write is due at once
        legacy_sidebar = profiles.get_profiles_sessions_sidebar(**sidebar[1])
    finally:
        carry_mod.uninstall_legacy_writer(writer)
    assert carry_mod._legacy_writer is None
    reader = GatedBatchReader()
    successor = SessionsRuntime(profiles, targets, capture_reader=reader)
    successor.start_background()
    try:
        assert wait_until(lambda: successor.ready, timeout=10)  # default list pending, carried views ready
        assert successor.carried == 2
        snapshot = successor.store.snapshot(successor.scope)
        assert json.loads(snapshot.view(*listed).encoded) == json.loads(json.dumps(legacy_list))
        assert json.loads(snapshot.view(*sidebar).encoded) == json.loads(json.dumps(legacy_sidebar))
        assert snapshot.get(view_key(successor.scope, *_default)) is None  # never served before capture
    finally:
        reader.release.set()
        successor.close()


def test_carried_fact_expires_to_unavailable(tmp_path):
    clock = Clock()
    store = FactStore()
    store.publish([captured(*VIEWS[0], body(['a']))])
    assert carry(tmp_path, clock).save(store)
    clock.now = 1059.0
    successor = FactStore()
    assert carry(tmp_path, clock).seed(successor) == 1
    successor._expiry.expire(successor, 1060.0)  # what the owner's ExpiryWorker does at valid_until
    from hermes_cli.fact_contract import Unavailable
    assert successor.snapshot(SCOPE).view(*VIEWS[0]) == Unavailable('validity_expired')


@pytest.mark.asyncio
async def test_legacy_lifespan_installs_and_removes_writer(profiles_on_disk, monkeypatch):
    from fastapi import FastAPI
    from hermes_cli.sessions_native_startup import lifespan
    monkeypatch.setenv('HERMES_FACTS_SESSIONS', '0')
    monkeypatch.setattr('sys.platform', 'linux')
    app = FastAPI()
    resolved = []
    real_targets = profiles._profile_targets
    monkeypatch.setattr(profiles, '_profile_targets', lambda label: resolved.append(label) or real_targets(label))
    async with lifespan(app):
        writer = carry_mod._legacy_writer
        assert writer is not None
        assert resolved == []  # legacy startup itself enumerates no profiles (deferred to the first offer)
        assert writer.path == carry_mod.carry_path(next(iter(profiles_on_disk.values())))
        assert resolved == ['sessions display carry']
        writer.path
        assert len(resolved) == 1  # resolved once
    assert carry_mod._legacy_writer is None
    monkeypatch.setenv('HERMES_SESSIONS_DISPLAY_CARRY', '0')
    async with lifespan(app):
        assert carry_mod._legacy_writer is None


# The real generation, captured before the autouse fixture stands in a fixed one.
_REAL_GENERATION = carry_mod._generation
A_SHA, B_SHA = 'a' * 40, 'b' * 40


def _checkout(tmp_path, monkeypatch, sha):
    """A checkout at ``sha`` that both the carry and the capture watchdog read as this tree's."""
    from hermes_cli import sessions_capture_process
    repo = tmp_path / 'repo'
    (repo / '.git' / 'refs' / 'heads').mkdir(parents=True, exist_ok=True)
    (repo / '.git' / 'HEAD').write_text('ref: refs/heads/main\n')
    _move(repo, sha)
    monkeypatch.setattr(carry_mod, '_generation', _REAL_GENERATION)
    monkeypatch.setattr(carry_mod, '_checkout_root', lambda: str(repo), raising=False)
    monkeypatch.setattr(sessions_capture_process, 'project_root_str', lambda: str(repo))
    return repo


def _move(repo, sha):
    (repo / '.git' / 'refs' / 'heads' / 'main').write_text(sha + '\n')


def _boot(monkeypatch, repo, fingerprint):
    """What hermes_bootstrap records for a process that started on ``fingerprint``."""
    import os
    from hermes_cli import git_fingerprint
    monkeypatch.setitem(git_fingerprint._process_boot, os.path.realpath(str(repo)), fingerprint)


def _rev(sha):
    return f'git:refs/heads/main:{sha}'


def test_checkout_pulled_before_first_write_never_labels_old_bodies_new(tmp_path, monkeypatch):
    """Review of 0acb7515: a writer booted on A whose checkout is pulled to B before its first write
    must not stamp its A-shaped bodies as B, so a successor booted on B never seeds them."""
    repo = _checkout(tmp_path, monkeypatch, A_SHA)
    _boot(monkeypatch, repo, _rev(A_SHA))
    clock = Clock()
    store = FactStore()
    store.publish([captured(*VIEWS[0], body(['old-shape']))])
    writer = DisplayCarry(tmp_path, SCOPE, VIEWS, clock=clock)  # no generation resolved yet
    _move(repo, B_SHA)  # hot pull before the first write
    writer.save(store)
    _boot(monkeypatch, repo, _rev(B_SHA))  # the successor starts on B
    assert DisplayCarry(tmp_path, SCOPE, VIEWS, clock=clock).seed(FactStore()) == 0


def test_carry_is_bound_to_the_boot_revision(tmp_path, monkeypatch):
    repo = _checkout(tmp_path, monkeypatch, A_SHA)
    clock = Clock()
    store = FactStore()
    store.publish([captured(*VIEWS[0], body(['x']))])
    # No boot record (a process that did not start through hermes_bootstrap): no carry either way.
    assert carry_mod._generation() is None
    assert not DisplayCarry(tmp_path, SCOPE, VIEWS, clock=clock).save(store)
    _boot(monkeypatch, repo, _rev(A_SHA))
    assert carry_mod._generation() == _rev(A_SHA)
    assert DisplayCarry(tmp_path, SCOPE, VIEWS, clock=clock).save(store)  # booted on A, still A: stamped A
    assert json.loads(carry_mod.carry_path(tmp_path).read_text())['generation'] == _rev(A_SHA)
    assert DisplayCarry(tmp_path, SCOPE, VIEWS, clock=clock).seed(FactStore()) == 1  # an A successor seeds it
    # Checkout pulled to B: this A process neither seeds nor writes any more.
    _move(repo, B_SHA)
    assert carry_mod._generation() is None
    assert DisplayCarry(tmp_path, SCOPE, VIEWS, clock=clock).seed(FactStore()) == 0
    clock.now += 30
    store.publish([captured(*VIEWS[0], body(['y']), observed=1030.0, serial=2)])
    assert not DisplayCarry(tmp_path, SCOPE, VIEWS, clock=clock).save(store, force=True)
    # A B successor never seeds the A-stamped file.
    _boot(monkeypatch, repo, _rev(B_SHA))
    assert DisplayCarry(tmp_path, SCOPE, VIEWS, clock=clock).seed(FactStore()) == 0
    # An unresolved ref is no identity.
    (repo / '.git' / 'refs' / 'heads' / 'main').unlink()
    _boot(monkeypatch, repo, 'git:refs/heads/main:unresolved')
    assert carry_mod._generation() is None
