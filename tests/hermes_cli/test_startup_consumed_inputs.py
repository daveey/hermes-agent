"""Consumed startup inputs, not loaded closure or whole-application startup proof.

Consumer tests execute real imported entry points, stopping at the first selected
branch effect. HTTP tests use the real ASGI/auth stack without entering lifespan.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hermes_cli import startup_observations as observations


KEYS = {
    'annotation': 'HERMES_FACTS_ANNOTATION',
    'board': 'HERMES_FACTS_BOARD',
    'links': 'HERMES_FACTS_LINKS',
    'tree': 'HERMES_FACTS_BOARD',
    'sessions_early': 'HERMES_FACTS_SESSIONS',
    'sessions_native': 'HERMES_FACTS_SESSIONS',
}
OFF = ('0', 'off', 'false', 'no')
VALUES = (None, '', '   ', '0', 'off', 'false', 'no', ' OFF ', ' FaLsE ',
          '1', 'yes', 'unexpected-private-value')


@pytest.fixture(autouse=True)
def registry(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: home)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('HERMES_HOME', str(home / 'hermes'))
    monkeypatch.setenv('HERMES_RUNTIME_DIR', str(home / 'runtime'))
    for key in set(KEYS.values()):
        monkeypatch.delenv(key, raising=False)
    value = observations.Registry()
    monkeypatch.setattr(observations, '_registry', value)
    return value


def rows(registry):
    return {row['site']: row for row in registry.snapshot()['sites']}


class SingleRead:
    """Only get(key, sentinel) is allowed; membership/iteration are not reads."""
    def __init__(self, key, value):
        self.key, self.value, self.calls = key, value, 0

    def get(self, key, default):
        assert key == self.key
        assert default is not None and not isinstance(default, str)
        self.calls += 1
        assert self.calls == 1, 'startup input was reread'
        return default if self.value is None else self.value

    def __contains__(self, key):
        raise AssertionError('presence must come from the single sentinel read')

    def __iter__(self):
        raise AssertionError('environment must not be enumerated')


def assert_receipt(row, site, value, policy, eligible, *, platform='linux', headless=True):
    assert row['site'] == site
    assert row['policy'] is policy
    assert row['eligible'] is eligible
    assert row['decision_count'] == row['evaluation_count'] == 1
    assert row['input_key'] == KEYS[site]
    assert row['input_present'] is (value is not None)
    assert row['default_used'] is (value is None)
    assert row['default_policy'] is (site != 'annotation')
    assert row['normalized_category'] == ('other_enabled' if policy else 'explicit_off')
    assert row['linux_gate'] is (None if site == 'links' else platform.startswith('linux'))
    assert row['headless_gate'] is (headless if site == 'sessions_early' else None)


@pytest.mark.parametrize('site', KEYS)
@pytest.mark.parametrize('value', VALUES)
def test_evaluate_single_consumed_read_and_normalized_receipt(registry, site, value):
    environ = SingleRead(KEYS[site], value)
    text = ('0' if site == 'annotation' else '1') if value is None else value
    policy = text.strip().lower() not in OFF
    assert registry.evaluate(site, environ, platform='linux', headless=True) == (policy, policy)
    first = registry.snapshot()
    assert first['schema_version'] == 1
    assert first['scope'] == 'process_startup_policy'
    assert first['state'] == 'observed'
    assert first['binding_coverage'] == first['loaded_closure'] == 'unobserved'
    assert first['effective_config_coverage'] == 'unobserved'
    assert first['full_provenance'] is False
    assert_receipt(rows(registry)[site], site, value, policy, policy)
    assert environ.calls == 1
    # Neither snapshot nor mutation of the caller's returned copy rereads input.
    next(row for row in first['sites'] if row['site'] == site)['policy'] = 'tampered'
    assert rows(registry)[site]['policy'] is policy
    assert environ.calls == 1
    if value == 'unexpected-private-value':
        serialized = json.dumps(registry.snapshot())
        assert value not in serialized
        assert hashlib.sha256(value.encode()).hexdigest() not in serialized


@pytest.mark.parametrize('site', KEYS)
@pytest.mark.parametrize('platform', ['linux', 'linux-test', 'darwin', 'win32'])
@pytest.mark.parametrize('headless', [True, False])
def test_gate_inputs_separate_policy_from_eligibility(registry, site, platform, headless):
    expected = ((site == 'links' or platform.startswith('linux')) and
                (site != 'sessions_early' or headless))
    assert registry.evaluate(site, {KEYS[site]: 'yes'}, platform=platform,
                             headless=headless) == (True, expected)
    assert_receipt(rows(registry)[site], site, 'yes', True, expected,
                   platform=platform, headless=headless)


def test_receipt_and_decision_are_published_together_after_input_read(registry):
    class ObservedRead:
        def get(self, key, default):
            snapshot = registry.snapshot()
            if snapshot['state'] == 'observed':
                before = next(row for row in snapshot['sites'] if row['site'] == 'links')
                assert before['decision_count'] == before['evaluation_count'] == 0
                assert before['policy'] is before['eligible'] is None
            else:
                assert snapshot['reason'] == 'busy'
            return '1'
    assert registry.evaluate('links', ObservedRead(), platform='linux') == (True, True)
    assert_receipt(rows(registry)['links'], 'links', '1', True, True)


@pytest.mark.parametrize('first,second', [('board', 'tree'), ('sessions_early', 'sessions_native')])
def test_shared_key_sites_keep_their_own_consumed_moment(registry, first, second):
    environ = {KEYS[first]: '1'}
    registry.evaluate(first, environ, platform='linux')
    environ[KEYS[first]] = '0'
    registry.evaluate(second, environ, platform='linux')
    assert_receipt(rows(registry)[first], first, '1', True, True)
    assert_receipt(rows(registry)[second], second, '0', False, False)
    assert registry.snapshot()['state'] == 'observed'


def test_unknown_and_legacy_decision_do_not_fabricate_consumption(registry):
    assert registry.decision('board', True, False)
    for site, row in rows(registry).items():
        assert row['evaluation_count'] == 0
        for field in ('input_key', 'input_present', 'default_used', 'default_policy',
                      'normalized_category', 'linux_gate', 'headless_gate'):
            assert row.get(field) is None
        if site == 'board':
            assert (row['policy'], row['eligible'], row['decision_count']) == (True, False, 1)
        else:
            assert (row['policy'], row['eligible'], row['decision_count']) == (None, None, 0)


@pytest.mark.parametrize('first_writer', ['legacy', 'evaluate', 'evaluate_twice'])
def test_duplicate_between_evaluate_and_legacy_is_sticky(registry, first_writer):
    if first_writer == 'legacy':
        assert registry.decision('links', False, False)
        registry.evaluate('links', {KEYS['links']: '1'}, platform='linux')
    elif first_writer == 'evaluate_twice':
        registry.evaluate('links', {KEYS['links']: '1'}, platform='linux')
        registry.evaluate('links', {KEYS['links']: '0'}, platform='linux')
    else:
        registry.evaluate('links', {KEYS['links']: '1'}, platform='linux')
        assert not registry.decision('links', False, False)
    assert registry.snapshot()['reason'] == 'invalid_event'
    registry.evaluate('tree', {}, platform='linux')
    assert registry.snapshot()['reason'] == 'invalid_event'
    assert rows(registry)['tree']['evaluation_count'] == 0


def test_busy_evaluation_latches_loss_and_never_publishes_partial_receipt(registry):
    completed = threading.Event()
    result = []
    def writer():
        try:
            result.append(registry.evaluate('tree', {}, platform='linux'))
        finally:
            completed.set()
    with registry._lock:
        thread = threading.Thread(target=writer)
        thread.start()
        finished = completed.wait(5)
        busy = registry.snapshot()
    thread.join(5)
    assert finished and not thread.is_alive()
    assert result == [(True, True)]  # observation loss must not change product policy
    assert busy['reason'] == 'busy'
    assert registry.snapshot()['reason'] == 'event_loss'
    row = rows(registry)['tree']
    assert row['decision_count'] == row['evaluation_count'] == 0
    registry.evaluate('links', {}, platform='linux')
    assert registry.snapshot()['reason'] == 'event_loss'
    assert rows(registry)['links']['evaluation_count'] == 0


@pytest.mark.parametrize('reason', ['inherited', 'unsupported_runtime'])
def test_refused_observation_does_not_change_evaluated_product_branch(registry, monkeypatch, reason):
    if reason == 'inherited':
        monkeypatch.setattr(registry, '_pid', -1)
    else:
        monkeypatch.setattr(observations, '_supported', lambda: False)
    with registry._lock:
        assert registry.evaluate('links', {}, platform='linux') == (True, True)
        assert registry.snapshot()['reason'] == reason


class BranchSelected(Exception):
    pass


@pytest.fixture
def consumers(monkeypatch):
    from hermes_cli import (fact_annotation_lifespan, fact_annotation_boot,
                            fact_board_startup, fact_links_startup, fact_tree_startup,
                            sessions_early_boot, sessions_native_startup,
                            kanban_session_activity, kanban_db, proof_home)
    from hermes_cli.web_routers import profiles
    selected = Mock(side_effect=BranchSelected)
    legacy = Mock(side_effect=BranchSelected)
    monkeypatch.setattr(fact_annotation_boot, 'prepare', selected)
    monkeypatch.setattr(fact_board_startup, 'BoardRuntime', selected)
    monkeypatch.setattr(fact_links_startup, 'LinksRuntime', selected)
    monkeypatch.setattr(fact_tree_startup, 'TreeRuntime', selected)
    monkeypatch.setattr(profiles, '_profile_targets', selected)
    monkeypatch.setattr(proof_home, 'assert_backend_home', selected)
    monkeypatch.setattr(kanban_session_activity, '_origin_scope', lambda: 'fixture-origin')
    monkeypatch.setattr(kanban_session_activity._links_refresher, 'resume', legacy)
    monkeypatch.setattr(fact_links_startup, '_runtimes', {})
    monkeypatch.setattr(kanban_db, 'get_current_board', lambda: 'fixture-board')
    monkeypatch.setattr(kanban_db, 'list_boards', list)
    monkeypatch.setattr(kanban_db, 'kanban_db_path', lambda **kw: 'fixture-path')
    api = SimpleNamespace(board_legacy=SimpleNamespace(resume=legacy))
    modules = {'annotation': fact_annotation_lifespan, 'links': fact_links_startup,
               'tree': fact_tree_startup, 'sessions_native': sessions_native_startup}
    def invoke(site, headless=True):
        if site == 'board':
            return fact_board_startup.start(api)
        if site == 'sessions_early':
            with sessions_early_boot.early_sessions(headless=headless, isolated=True) as owner:
                assert owner is None
            return
        async def run():
            async with modules[site].lifespan(SimpleNamespace(state=SimpleNamespace())):
                pass
        return asyncio.run(run())
    return SimpleNamespace(invoke=invoke, selected=selected, legacy=legacy)


@pytest.mark.platforms('linux')
@pytest.mark.parametrize('site', KEYS)
@pytest.mark.parametrize('value', VALUES)
def test_real_consumers_publish_same_evaluation_before_branch_effects(
        registry, consumers, monkeypatch, site, value):
    if value is not None:
        monkeypatch.setenv(KEYS[site], value)
    text = ('0' if site == 'annotation' else '1') if value is None else value
    policy = text.strip().lower() not in OFF
    original_get = os.environ.get
    reads = []
    def consumed_get(key, default=None):
        if key == KEYS[site]:
            assert default is not None and not isinstance(default, str)
            reads.append(key)
            assert len(reads) == 1
        return original_get(key, default)
    monkeypatch.setattr(os.environ, 'get', consumed_get)
    def selected_effect(*args, **kwargs):
        # Receipt and legacy decision must both precede the selected effect.
        assert_receipt(rows(registry)[site], site, value, policy, policy)
        raise BranchSelected()
    consumers.selected.side_effect = selected_effect
    consumers.legacy.side_effect = selected_effect
    if policy or site in ('board', 'links'):
        with pytest.raises(BranchSelected):
            consumers.invoke(site)
    else:
        consumers.invoke(site)
    assert reads == [KEYS[site]]
    assert_receipt(rows(registry)[site], site, value, policy, policy)
    assert consumers.selected.call_count == int(policy)
    assert consumers.legacy.call_count == int(not policy and site in ('board', 'links'))
    assert all(row['evaluation_count'] == row['decision_count'] == 0
               for name, row in rows(registry).items() if name != site)


@pytest.mark.platforms('linux')
def test_real_early_consumer_headless_gate_records_enabled_but_ineligible(
        registry, consumers, monkeypatch):
    monkeypatch.setenv(KEYS['sessions_early'], '1')
    consumers.invoke('sessions_early', headless=False)
    consumers.selected.assert_not_called()
    consumers.legacy.assert_not_called()
    assert_receipt(rows(registry)['sessions_early'], 'sessions_early', '1', True, False,
                   headless=False)


@pytest.mark.parametrize('observation_fault', [False, True])
def test_authenticated_http_exposes_retained_consumption_without_rereading(
        registry, monkeypatch, observation_fault):
    from fastapi.testclient import TestClient
    from hermes_cli import runtime_evidence, web_server
    # First web_server import legitimately consumes early startup policy. This
    # HTTP-only fixture owns a fresh registry after that assembly, not a boot.
    registry = observations.Registry()
    monkeypatch.setattr(observations, '_registry', registry)
    secret = 'private-fixture-consumed-input'
    if observation_fault:
        def broken_record(*args):
            raise MemoryError(secret)
        monkeypatch.setattr(registry, '_record', broken_record)
    registry.evaluate('links', {KEYS['links']: secret}, platform='linux')
    retained = registry.snapshot()
    assert retained['state'] == ('invalid' if observation_fault else 'observed')
    assert retained['reason'] == ('event_loss' if observation_fault else None)
    monkeypatch.setattr(runtime_evidence, 'ledger_metadata', lambda: {'state': 'unavailable'})
    # No lifespan context: this executes HTTP/auth only, never boots real services.
    client = TestClient(web_server.app)
    try:
        denied = client.get('/api/runtime/evidence')
        assert denied.status_code == 401
        assert 'startup' not in denied.json()
        client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
        first = client.get('/api/runtime/evidence')
        assert first.status_code == 200
        assert first.headers['cache-control'] == 'no-store'
        assert first.json()['startup'] == retained
        monkeypatch.setenv(KEYS['links'], '0')
        monkeypatch.setenv(KEYS['annotation'], '1')
        def forbidden(*args, **kwargs):
            raise AssertionError('GET attempted a new startup evaluation')
        monkeypatch.setattr(registry, 'evaluate', forbidden)
        second = client.get('/api/runtime/evidence')
        assert second.status_code == 200
        assert second.headers['cache-control'] == 'no-store'
        assert second.json()['startup'] == retained
        assert secret not in second.text
        assert hashlib.sha256(secret.encode()).hexdigest() not in second.text
        assert second.json()['full_provenance'] is False
        assert all(row['evaluation_count'] == 0 for row in second.json()['startup']['sites']
                   if row['site'] != 'links')
    finally:
        client.close()


def test_bad_context_refuses_before_read_and_input_failure_keeps_unknown(registry):
    class Unreadable:
        def get(self, key, default):
            raise LookupError('fixture read failed')
    with pytest.raises(ValueError, match='unknown fixed startup site'):
        registry.evaluate('unknown', Unreadable(), platform='linux')
    with pytest.raises(TypeError, match='platform must be string'):
        registry.evaluate('board', Unreadable())
    with pytest.raises(LookupError, match='fixture read failed'):
        registry.evaluate('board', Unreadable(), platform='linux')
    assert all(row['evaluation_count'] == row['decision_count'] == 0
               for row in rows(registry).values())


@pytest.mark.platforms('linux')
@pytest.mark.parametrize('site', KEYS)
@pytest.mark.parametrize('value', ['0', '1'])
def test_observer_failure_does_not_prevent_real_consumer_effect(
        registry, consumers, monkeypatch, site, value):
    monkeypatch.setenv(KEYS[site], value)
    failure = MemoryError('private observer failure')
    def broken_record(*args):
        raise failure
    monkeypatch.setattr(registry, '_record', broken_record)
    if value == '1' or site in ('board', 'links'):
        with pytest.raises(BranchSelected):
            consumers.invoke(site)
    else:
        consumers.invoke(site)
    assert registry.snapshot()['reason'] == 'event_loss'
    assert consumers.selected.call_count == int(value == '1')
    assert consumers.legacy.call_count == int(value == '0' and site in ('board', 'links'))
    assert all(row['decision_count'] == row['evaluation_count'] == 0
               for row in rows(registry).values())


def test_input_mutation_after_consumption_cannot_change_receipt(registry):
    class MutatingInput(dict):
        def get(self, key, default=None):
            consumed = super().get(key, default)
            self[key] = '1'
            return consumed
    mapping = MutatingInput({KEYS['links']: '0'})
    assert registry.evaluate('links', mapping) == (False, False)
    assert mapping[KEYS['links']] == '1'
    assert_receipt(rows(registry)['links'], 'links', '0', False, False)

