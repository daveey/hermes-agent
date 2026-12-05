"""Public routed completions use the gateway FIFO, not viewer or inline authority."""
import asyncio
from dataclasses import FrozenInstanceError

import pytest

from hermes_cli.plugin_completions import (
    RoutedCompletionRefusal, admit_routed_completion, read_routed_completion,
)
from tests.gateway.test_session_end_delegations import _local


def test_consumer_imports_are_public_but_private_routing_stays_private(tmp_path):
    from hermes_cli.plugin_validate import validate_plugin_dir
    from tests.hermes_cli.test_plugin_validate_private_imports import _plugin, _private_warnings
    public = ('from hermes_cli.plugin_completions import (RoutedCompletionReceipt, RoutedCompletionRefusal, '
              'admit_routed_completion, read_routed_completion)\n')
    clean = _plugin(tmp_path / 'consumer', {'completion.py': public})
    assert _private_warnings(validate_plugin_dir(clean)) == []
    bad = _plugin(tmp_path / 'private', {'completion.py': (
        public + 'import hermes_cli.plugin_completions\n'
        'from hermes_cli.plugin_completions import _runtime\n'
        'from gateway.session_authorities import authority_for_home\n')})
    warnings = '\n'.join(_private_warnings(validate_plugin_dir(bad)))
    assert 'hermes_cli.plugin_completions._runtime' in warnings
    assert 'gateway.session_authorities.authority_for_home' in warnings
    assert 'completion.py:2 hermes_cli.plugin_completions' in warnings


@pytest.mark.asyncio
async def test_native_reset_does_not_replay_a_predecessor_receipt(tmp_path, monkeypatch):
    from gateway.platforms.event import MessageEvent
    from gateway.session_ingress_context import native_callback
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'h1')
    _serve(runner, monkeypatch)
    args = dict(home=tmp_path, session_id=metadata['gateway_session_id'], producer_id='same-key', text='result')
    old = await asyncio.to_thread(admit_routed_completion, **args)
    runner.session_store.reset_session(metadata['gateway_session_key'])
    human = MessageEvent(text='new conversation', source=adapter.build_source(chat_id='42', chat_type='dm',
                                                                           user_id='42'), message_id='h2')
    with native_callback(runner, human, tmp_path):
        fresh = await authority.admit_native(human)
    assert fresh.ref.session_id != old.session_id
    current = dict(args, session_id=fresh.ref.session_id)
    assert await asyncio.to_thread(read_routed_completion, **current) is None
    admitted = await asyncio.to_thread(admit_routed_completion, **current)
    assert admitted.session_id == fresh.ref.session_id and admitted.admission_id != old.admission_id
    assert await asyncio.to_thread(read_routed_completion, **current) == admitted
    assert await asyncio.to_thread(read_routed_completion, **args) == old
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('cold', [False, True])
async def test_local_reset_aliases_share_the_creation_fifo(tmp_path, monkeypatch, cold):
    from dataclasses import replace
    from gateway.session_mutations import mutate_session
    runner, authority, ref, actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    actor = replace(actor, capabilities=actor.capabilities | {'session:control'})
    row = authority.persistence.sessions.get(ref.session_id)
    reset = await mutate_session(authority, actor, ref, dict(session_id=ref.session_id,
        request_id='reset', expected_revision=row.runtime_revision, expected_generation=row.runtime_generation,
        operation='reset', payload={}))
    tip = reset['target_session_id']
    assert tip != ref.session_id
    if cold:
        authority.sessions.clear()
    args = dict(home=tmp_path, session_id=ref.session_id, producer_id='after-reset', text='done')
    receipt = await asyncio.to_thread(admit_routed_completion, **args)
    assert receipt.session_id == ref.session_id
    assert await asyncio.to_thread(read_routed_completion, **dict(args, session_id=tip)) == receipt
    assert await asyncio.to_thread(admit_routed_completion, **dict(args, session_id=tip)) == receipt
    assert len(authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)) == 1
    runner.session_store.close_all_db_handles()


@pytest.mark.parametrize('operation', [read_routed_completion, admit_routed_completion])
def test_config_error_text_is_not_a_public_refusal(tmp_path, operation):
    (tmp_path / 'config.yaml').write_text('persistence:\n  provider: secret-sentinel-not-a-provider\n')
    with pytest.raises(RoutedCompletionRefusal) as error:
        operation(home=tmp_path, session_id='session', producer_id='producer', text='result')
    assert error.value.reason == 'storage_unavailable' and error.value.kind == 'blocked'
    assert 'secret-sentinel' not in str(error.value)


@pytest.mark.parametrize('reason,kind', [('storage_unavailable', 'transient'),
                                       ('permission_denied', 'blocked'), ('secret-sentinel', 'blocked')])
@pytest.mark.asyncio
async def test_owner_refusal_is_bounded_and_classified(tmp_path, monkeypatch, reason, kind):
    from persistence import AuthorityRefusal
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)

    async def refuse(*args, **kwargs):
        raise AuthorityRefusal(reason, detail='connector-secret-sentinel')

    monkeypatch.setattr(authority, 'admit_automation', refuse)
    with pytest.raises(RoutedCompletionRefusal) as error:
        await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=ref.session_id,
                                producer_id='producer', text='result')
    assert error.value.kind == kind
    assert 'sentinel' not in str(error.value)
    assert error.value.reason == ('store_refused' if reason == 'secret-sentinel' else 'store_' + reason)
    runner.session_store.close_all_db_handles()


@pytest.mark.parametrize('field,value', [
    ('session_id', ''), ('session_id', ' '), ('session_id', 3), ('session_id', 'a\x00b'),
    ('producer_id', ''), ('producer_id', ' '), ('producer_id', None), ('producer_id', 'a\x00b'),
    ('text', ''), ('text', ' '), ('text', None), ('text', 'a\x00b'), ('home', '/not/a/Path'),
])
def test_invalid_payload_is_refused_before_any_store_read(tmp_path, field, value):
    args = dict(home=tmp_path, session_id='session', producer_id='producer', text='result')
    args[field] = value
    for operation in (read_routed_completion, admit_routed_completion):
        with pytest.raises(RoutedCompletionRefusal, match='invalid_payload'):
            operation(**args)


@pytest.mark.parametrize('timeout', [True, '1', None, 0, -1, float('nan'), float('inf')])
def test_invalid_timeout_is_refused_before_lookup(tmp_path, timeout):
    with pytest.raises(RoutedCompletionRefusal, match='invalid_timeout'):
        admit_routed_completion(home=tmp_path, session_id='session', producer_id='producer', text='result',
                                timeout=timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['unpublished', 'closed', 'stopped', 'not_running', 'no_loop'])
async def test_unavailable_owner_is_not_missing(tmp_path, monkeypatch, state):
    from hermes_cli import plugins
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    separate = None
    if state == 'unpublished':
        monkeypatch.setattr(plugins, '_published_gateway_message_injector', None)
    elif state in ('closed', 'stopped'):
        separate = asyncio.new_event_loop()
        if state == 'closed':
            separate.close()
        runner._gateway_loop = separate
    elif state == 'not_running':
        runner._running = False
    else:
        runner._gateway_loop = None
    try:
        with pytest.raises(RoutedCompletionRefusal) as error:
            await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=ref.session_id,
                                    producer_id='producer', text='result', timeout=0.05)
        assert error.value.reason == 'gateway_unavailable' and error.value.kind == 'transient'
        assert not authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
    finally:
        if separate is not None and not separate.is_closed():
            separate.close()
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_inline_history_is_not_adopted_or_sent_to_inline_queue(tmp_path, monkeypatch):
    from tests.fixtures.storage_seed import seed_session
    runner, authority, _ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    seed_session(authority.persistence, 'inline', 'cli')
    with pytest.raises(RoutedCompletionRefusal, match='unsupported_surface'):
        await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id='inline',
                                producer_id='producer', text='result')
    assert not authority.persistence.bindings.binding_marks('inline').policy
    assert 'inline' not in authority.sessions
    assert not authority.persistence.admissions.list(session_id='inline', pending_only=False)
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_draining_owner_preserves_admission_guards(tmp_path, monkeypatch):
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    runner._draining = True
    with pytest.raises(RoutedCompletionRefusal) as error:
        await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=ref.session_id,
                                producer_id='producer', text='result')
    assert error.value.reason == 'store_runtime_draining' and error.value.kind == 'transient'
    assert not authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_matching_native_human_identity_is_not_a_producer_receipt(tmp_path, monkeypatch):
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
    _serve(runner, monkeypatch)
    args = dict(home=tmp_path, session_id=metadata['gateway_session_id'], producer_id='human', text='human')
    assert await asyncio.to_thread(read_routed_completion, **args) is None
    receipt = await asyncio.to_thread(admit_routed_completion, **args)
    assert receipt.status == 'admitted'
    assert len(authority.persistence.admissions.list(session_id=metadata['gateway_session_id'], pending_only=False)) == 2
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_compression_tip_and_root_read_the_same_receipt(tmp_path, monkeypatch):
    from persistence.conversation.lineage import CompressionChild
    from persistence.conversation.messages import NewMessage
    from tests.fixtures.storage_seed import seed_messages
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
    _serve(runner, monkeypatch)
    root = metadata['gateway_session_id']
    tip = root + '-tip'
    seed_messages(authority.persistence, root, {'role': 'user', 'content': 'human'})
    authority.persistence.lineage.publish_compression_child(root, CompressionChild(session_id=tip, source='discord'),
        [NewMessage.from_live({'role': 'user', 'content': 'summary'})], require_compression_lease=False)
    assert runner.session_store.advance_compression_session(metadata['gateway_session_key'], root, tip) is not None
    args = dict(home=tmp_path, session_id=tip, producer_id='producer', text='result')
    receipt = await asyncio.to_thread(admit_routed_completion, **args)
    assert receipt.session_id == root
    assert await asyncio.to_thread(read_routed_completion, **dict(args, session_id=root)) == receipt
    assert await asyncio.to_thread(read_routed_completion, **args) == receipt
    runner.session_store.close_all_db_handles()


def test_real_foreign_reader_is_not_accepted_as_the_requested_profile(tmp_path, monkeypatch):
    from hermes_cli import plugin_completions
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session
    other = tmp_path / 'other'
    other.mkdir()
    with open_persistence(profile_scope(home=other)) as store:
        seed_session(store, 'foreign', 'cli')
    original = plugin_completions.open_persistence_reader
    monkeypatch.setattr(plugin_completions, 'open_persistence_reader', lambda home: original(other))
    for operation in (read_routed_completion, admit_routed_completion):
        with pytest.raises(RoutedCompletionRefusal, match='foreign_profile'):
            operation(home=tmp_path, session_id='foreign', producer_id='producer', text='result')


@pytest.mark.asyncio
async def test_retained_authority_does_not_override_current_profile_policy(tmp_path, monkeypatch):
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
    _serve(runner, monkeypatch)
    # Discovery retired this home while its authority is still retained. Use the
    # real plugin ownership policy; do not substitute an admission/authz answer.
    monkeypatch.setattr(runner, '_served_profile_for_home', lambda home: None)
    with pytest.raises(RoutedCompletionRefusal, match='foreign_profile'):
        await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=metadata['gateway_session_id'],
                                producer_id='producer', text='result')
    assert len(authority.persistence.admissions.list(session_id=metadata['gateway_session_id'], pending_only=False)) == 1
    runner.session_store.close_all_db_handles()


@pytest.mark.parametrize('failure,reason,kind', [
    ('transient', 'storage_unavailable', 'transient'), ('unavailable', 'storage_unavailable', 'transient'),
    ('os', 'storage_unavailable', 'transient'), ('capability', 'capability_unsupported', 'blocked'),
    ('configuration', 'configuration_unavailable', 'transient'),
])
def test_store_open_failure_classification_never_exposes_details(tmp_path, monkeypatch, failure, reason, kind):
    from hermes_cli import plugin_completions
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from persistence import CapabilityUnsupported, StoreUnavailable, TransientStoreError
    errors = {'transient': TransientStoreError('secret-sentinel'), 'unavailable': StoreUnavailable('secret-sentinel'),
              'os': OSError('secret-sentinel'), 'capability': CapabilityUnsupported('secret-sentinel'),
              'configuration': ConfigBackendUnavailable('secret-sentinel')}

    def refuse(_home):
        raise errors[failure]

    monkeypatch.setattr(plugin_completions, 'open_persistence_reader', refuse)
    for operation in (read_routed_completion, admit_routed_completion):
        with pytest.raises(RoutedCompletionRefusal) as error:
            operation(home=tmp_path, session_id='session', producer_id='producer', text='result')
        assert error.value.reason == reason and error.value.kind == kind
        assert 'sentinel' not in str(error.value)


def test_recorded_route_reads_real_tip_root_and_absent_rows(tmp_path):
    from hermes_cli.plugin_completions import _recorded_route
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, 'root', 'discord', end_reason='compression', session_key='root-route')
        seed_session(store, 'tip', 'discord', parent_session_id='root', session_key='tip-route')
        assert store.lineage.tip('root') == 'tip'
        assert _recorded_route(store, 'root') == 'tip-route'
        seed_session(store, 'fallback-root', 'discord', end_reason='compression', session_key='root-only')
        # None inherits the parent's key; an explicit empty key exercises fallback.
        seed_session(store, 'empty-tip', 'discord', parent_session_id='fallback-root', session_key='')
        assert store.sessions.get('empty-tip').session_key == ''
        assert store.lineage.tip('fallback-root') == 'empty-tip'
        assert _recorded_route(store, 'fallback-root') == 'root-only'
        assert _recorded_route(store, 'unknown') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['api_server', 'no_committed_turn', 'local_adapter_gone', 'local_route_changed'])
async def test_resolver_refusals_use_actual_route_and_adapter_state(tmp_path, monkeypatch, failure):
    from hermes_cli import plugin_completions
    from gateway.config import Platform
    from tests.gateway.test_automation_notification_category import _native_owner
    if failure.startswith('local_'):
        runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
        sid = ref.session_id
        original = plugin_completions._resolve

        def interrupted_resolve(*args):
            resolved = original(*args)
            if failure == 'local_adapter_gone':
                from gateway.session_local_recovery import local_adapter_map
                local_adapter_map(authority).pop(Platform.LOCAL)
            return resolved

        monkeypatch.setattr(plugin_completions, '_resolve', interrupted_resolve)
        if failure == 'local_route_changed':
            from gateway import session_local_recovery
            restore = session_local_recovery.restore_local_session

            def changed_after_restore(*args):
                result = restore(*args)
                authority.sessions[sid].route = 'another-local-route'
                return result

            monkeypatch.setattr(session_local_recovery, 'restore_local_session', changed_after_restore)
    else:
        runner, authority, adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
        sid = metadata['gateway_session_id']
        if failure == 'api_server':
            runner.session_store.lookup_by_session_key(metadata['gateway_session_key']).origin.platform = Platform.API_SERVER
        else:
            from tests.fixtures.storage_seed import seed_session
            source = adapter.build_source(chat_id='99', chat_type='dm', user_id='42')
            entry = runner.session_store.get_or_create_session(source)
            sid = entry.session_id
            if authority.persistence.sessions.get(sid) is None:
                seed_session(authority.persistence, sid, 'discord', session_key=entry.session_key)
    _serve(runner, monkeypatch)
    expected = {'api_server': 'unsupported_surface', 'no_committed_turn': 'no_committed_turn',
                'local_adapter_gone': 'adapter_unavailable', 'local_route_changed': 'route_moved'}[failure]
    before = authority.persistence.admissions.list(session_id=sid, pending_only=False)
    with pytest.raises(RoutedCompletionRefusal) as error:
        await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=sid,
                                producer_id='producer', text='result')
    assert error.value.reason == expected and error.value.kind == 'blocked'
    assert authority.persistence.admissions.list(session_id=sid, pending_only=False) == before
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_warm_local_restore_is_not_duplicated(tmp_path, monkeypatch):
    from gateway import session_local_recovery
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    session_local_recovery.restore_local_session(authority, ref.session_id)
    original, calls = session_local_recovery.restore_local_session, []

    def counted_restore(*args):
        calls.append(args[1])
        return original(*args)

    monkeypatch.setattr(session_local_recovery, 'restore_local_session', counted_restore)
    receipt = await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=ref.session_id,
                                     producer_id='producer', text='result')
    # One route preparation plus the authority's own automation validation.
    assert receipt.status == 'admitted' and calls == [ref.session_id, ref.session_id]
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_native_source_comes_from_commit_not_stale_live_cache(tmp_path, monkeypatch):
    from dataclasses import replace
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
    _serve(runner, monkeypatch)
    sid = metadata['gateway_session_id']
    live = authority.sessions[sid]
    live.source = replace(live.source, user_id='obsolete-sender')
    receipt = await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=sid,
                                     producer_id='producer', text='result')
    assert receipt.status == 'admitted'
    row = authority.persistence.admissions.get(admission_id=receipt.admission_id)
    assert row.payload['native_text_v1']['source']['user_id'] == '42'
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['cold', 'empty_live_route'])
async def test_native_recorded_route_restores_without_a_live_source(tmp_path, monkeypatch, state):
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
    _serve(runner, monkeypatch)
    sid = metadata['gateway_session_id']
    if state == 'cold':
        authority.sessions.clear()
    else:
        authority.sessions[sid].route = ''
    receipt = await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=sid,
                                     producer_id='cold-native', text='result')
    assert receipt.status == 'admitted'
    assert len(authority.persistence.admissions.list(session_id=sid, pending_only=False)) == 2
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('cut', ['before_read', 'during_read'])
async def test_post_commit_deletion_is_uncertain_not_a_successful_absence(tmp_path, monkeypatch, cut):
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    original_admit = authority.admit_automation
    lineage_type = type(authority.persistence.lineage)
    original_lineage, committed = lineage_type.lineage, []

    def delete():
        assert ref.session_id in authority.persistence.sessions.delete(ref.session_id, media_root=str(tmp_path / 'media'))

    async def commit_then_delete(*args, **kwargs):
        result = await original_admit(*args, **kwargs)
        # Ordinary deletion refuses a queued admission. Settle it through the
        # real repository first, then exercise deletion of its retained receipt.
        store = authority.persistence
        claimed = await asyncio.to_thread(store.admissions.claim, epoch=authority.epoch, session_id=ref.session_id)
        await asyncio.to_thread(store.admissions.settle, epoch=authority.epoch, admission_id=claimed.admission_id,
                                generation=claimed.generation, outcome='completed', result=None)
        committed.append(True)
        if cut == 'before_read':
            await asyncio.to_thread(delete)
        return result

    def delete_during_read(repository, sid):
        if committed and cut == 'during_read':
            committed.clear()
            delete()
        return original_lineage(repository, sid)

    monkeypatch.setattr(authority, 'admit_automation', commit_then_delete)
    monkeypatch.setattr(lineage_type, 'lineage', delete_during_read)
    with pytest.raises(RoutedCompletionRefusal) as error:
        await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=ref.session_id,
                                producer_id='producer', text='result')
    assert error.value.reason == 'admission_not_committed' and error.value.kind == 'transient'
    runner.session_store.close_all_db_handles()


def _serve(runner, monkeypatch):
    from hermes_cli import plugins
    runner._running = True
    runner._gateway_loop = asyncio.get_running_loop()
    monkeypatch.setattr(plugins, '_published_gateway_message_injector', (runner, None))


@pytest.mark.asyncio
async def test_local_durable_replay_and_payload_conflict(tmp_path, monkeypatch):
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    args = dict(home=tmp_path, session_id=ref.session_id, producer_id='terminal:job:final', text='result')
    assert await asyncio.to_thread(read_routed_completion, **args) is None
    first = await asyncio.to_thread(admit_routed_completion, **args)
    assert first.status == 'admitted' and first.session_id == ref.session_id and first.admission_id
    assert await asyncio.to_thread(admit_routed_completion, **args) == first
    assert await asyncio.to_thread(read_routed_completion, **args) == first
    with pytest.raises(FrozenInstanceError):
        first.status = 'missing'
    for operation in (read_routed_completion, admit_routed_completion):
        with pytest.raises(RoutedCompletionRefusal) as error:
            await asyncio.to_thread(operation, **dict(args, text='changed'))
        assert error.value.reason == 'admission_payload_mismatch' and error.value.kind == 'blocked'
    rows = authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
    assert len(rows) == 1 and rows[0].payload['text'] == 'result'
    assert rows[0].request_id == args['producer_id']
    assert rows[0].principal_id.startswith('automation:')
    assert 'local_automation_v1' in rows[0].payload
    runner.session_store.close_all_db_handles()


def test_fresh_process_cold_owner_and_receipt_recovery(tmp_path):
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    script = root / 'tests/hermes_cli/fixtures/routed_completion_owner.py'
    home = tmp_path / 'home'
    home.mkdir()
    env = dict(os.environ, HERMES_HOME=str(home))

    def run(phase, sid=''):
        completed = subprocess.run([sys.executable, '-c',
            'import runpy,sys; sys.argv=sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")',
            str(script), str(home), phase, sid], cwd=root, env=env,
            capture_output=True, text=True, timeout=60, check=True)
        return json.loads(completed.stdout.splitlines()[-1])

    sid = run('prepare')['session_id']
    first = run('admit', sid)
    assert first['cold_before'] and first['viewers'] == 0 and first['admissions'] == 1
    for phase in ('read', 'replay'):
        recovered = run(phase, sid)
        assert recovered['viewers'] == 0
        assert recovered['admissions'] == 1 and recovered['receipt'] == first['receipt']
    assert run('outage', sid) == {'reason': 'configuration_unavailable', 'kind': 'transient', 'loop_alive': True}


@pytest.mark.asyncio
@pytest.mark.parametrize('detached', [False, True])
async def test_native_and_detached_keep_provenance_and_exact_receipt(tmp_path, monkeypatch, detached):
    from gateway.session_detached import detach
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
    _serve(runner, monkeypatch)
    sid = metadata['gateway_session_id']
    if detached:
        detach(authority, authority.sessions[sid], sid)
        # The already-detached owner delivers locally, even after its original
        # messaging connector disconnects or revokes the old native sender.
        from gateway.config import Platform
        runner.adapters.pop(Platform.DISCORD)
        monkeypatch.setenv('DISCORD_ALLOWED_USERS', 'another-user')
    args = dict(home=tmp_path, session_id=sid, producer_id='job-final', text='done')
    first, second = await asyncio.gather(*(asyncio.to_thread(admit_routed_completion, **args) for _ in range(2)))
    assert first == second and first.status == 'admitted'
    rows = authority.persistence.admissions.list(session_id=sid, pending_only=False)
    assert len(rows) == 2  # one authentic native ingress and one producer
    if detached:
        assert 'local_automation_v1' in rows[-1].payload
        assert rows[-1].principal_id.startswith('automation:agent:main:detached:')
    else:
        envelope = rows[-1].payload['native_text_v1']
        human = rows[0].payload['native_text_v1']
        assert envelope['provenance'] == human['provenance']
        assert envelope['source'] == {k: v for k, v in human['source'].items() if k != 'message_id'}
        assert envelope['automation']['identity'] == args['producer_id']
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['unauthorized', 'disconnected', 'connector_changed', 'route_moved'])
async def test_native_current_policy_and_route_refusals(tmp_path, monkeypatch, failure):
    from gateway.config import Platform
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
    _serve(runner, monkeypatch)
    sid = metadata['gateway_session_id']
    if failure == 'unauthorized':
        monkeypatch.setenv('DISCORD_ALLOWED_USERS', 'other-user')
    elif failure == 'disconnected':
        runner.adapters.pop(Platform.DISCORD)
    elif failure == 'connector_changed':
        adapter.config.token = 'another-connector'
    else:
        # The persisted route moved before its loop announcement publishes a
        # detached owner. Do not follow the old route into the new conversation.
        monkeypatch.setattr(runner.session_store, 'route_named', None)
        runner.session_store.reset_session(metadata['gateway_session_key'])
    with pytest.raises(RoutedCompletionRefusal) as error:
        await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=sid,
                                producer_id='job-final', text='must not enter')
    assert error.value.kind == 'blocked'
    if failure == 'unauthorized':
        assert error.value.reason == 'unauthorized'
    if failure == 'route_moved':
        assert error.value.reason == 'route_moved'
    assert len(authority.persistence.admissions.list(session_id=sid, pending_only=False)) == 1
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_read_during_real_session_deletion_has_qualified_empty_result(tmp_path, monkeypatch):
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    lineage_type = type(authority.persistence.lineage)
    original = lineage_type.lineage
    deleted = []

    def delete_before_lineage(repository, sid):
        # The public reader has observed the session. A real independent writer
        # deletes it before the next domain read; no fabricated lineage response.
        deleted.extend(authority.persistence.sessions.delete(sid, media_root=str(tmp_path / 'media')))
        return original(repository, sid)

    monkeypatch.setattr(lineage_type, 'lineage', delete_before_lineage)
    assert await asyncio.to_thread(read_routed_completion, home=tmp_path, session_id=ref.session_id,
                                   producer_id='producer', text='result') is None
    assert ref.session_id in deleted
    assert authority.persistence.sessions.get(ref.session_id) is None
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_distinct_producers_with_identical_text_do_not_alias(tmp_path, monkeypatch):
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    args = dict(home=tmp_path, session_id=ref.session_id, producer_id='first', text='same text')
    first = await asyncio.to_thread(admit_routed_completion, **args)
    second_args = dict(args, producer_id='second')
    assert await asyncio.to_thread(read_routed_completion, **second_args) is None
    second = await asyncio.to_thread(admit_routed_completion, **second_args)
    assert second.admission_id != first.admission_id
    assert await asyncio.to_thread(read_routed_completion, **args) == first
    assert await asyncio.to_thread(read_routed_completion, **second_args) == second
    assert len(authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)) == 2
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['entry_missing', 'origin_missing', 'suspended'])
async def test_native_route_unavailable_is_explicit_and_nonexecuting(tmp_path, monkeypatch, failure):
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
    _serve(runner, monkeypatch)
    entry = runner.session_store.lookup_by_session_key(metadata['gateway_session_key'])
    if failure == 'entry_missing':
        runner.session_store._entries.pop(metadata['gateway_session_key'])
    elif failure == 'origin_missing':
        entry.origin = None
    else:
        entry.suspended = True
    with pytest.raises(RoutedCompletionRefusal) as error:
        await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=metadata['gateway_session_id'],
                                producer_id='job-final', text='must not enter')
    assert error.value.reason == ('route_suspended' if failure == 'suspended' else 'route_not_found')
    assert error.value.kind == 'blocked'
    assert len(authority.persistence.admissions.list(session_id=metadata['gateway_session_id'], pending_only=False)) == 1
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_cold_local_restore_without_viewer(tmp_path, monkeypatch):
    from gateway.session_local_recovery import local_adapter
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    authorization_reads = []
    original_authorize = runner._is_user_authorized_for_source

    def observed_authorize(source, **kwargs):
        authorization_reads.append(source)
        return original_authorize(source, **kwargs)

    monkeypatch.setattr(runner, '_is_user_authorized_for_source', observed_authorize)
    authority.sessions.clear()
    # Boot can leave closed local receipts out of both live maps. Restoration
    # must publish the route from its private binding, not trust a warm index.
    runner.session_store._entries.clear()
    local_adapter(authority).sources.clear()
    args = dict(home=tmp_path, session_id=ref.session_id, producer_id='job-final', text='cold')
    result = await asyncio.to_thread(admit_routed_completion, **args)
    assert result is not None and result.status == 'admitted'
    # Local receipt authority is not a messaging-policy acquisition.
    assert authorization_reads == []
    assert not authority.sessions[ref.session_id].subscribers
    assert len(authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)) == 1
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_timeout_is_uncertain_then_replay_is_exactly_once(tmp_path, monkeypatch):
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    pending = []
    original = authority.admit_automation

    async def delayed(*args, **kwargs):
        pending.append(asyncio.current_task())
        result = await original(*args, **kwargs)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(authority, 'admit_automation', delayed)
    args = dict(home=tmp_path, session_id=ref.session_id, producer_id='job-final', text='late ACK')
    try:
        with pytest.raises(RoutedCompletionRefusal) as error:
            await asyncio.to_thread(admit_routed_completion, **args, timeout=0.01)
        assert error.value.reason == 'admission_timeout' and error.value.kind == 'transient'
        await asyncio.wait_for(entered.wait(), 10)
        observed = await asyncio.to_thread(read_routed_completion, **args)
        assert observed.status == 'admitted'
        assert await asyncio.to_thread(admit_routed_completion, **args) == observed
        assert len(authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)) == 1
    finally:
        release.set()
        await asyncio.gather(*pending)
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_offline_receipt_survives_route_move_and_no_gateway(tmp_path, monkeypatch):
    from hermes_cli import plugins
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, _authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
    _serve(runner, monkeypatch)
    args = dict(home=tmp_path, session_id=metadata['gateway_session_id'], producer_id='job-final', text='done')
    first = await asyncio.to_thread(admit_routed_completion, **args)
    runner.session_store.reset_session(metadata['gateway_session_key'])
    monkeypatch.setattr(plugins, '_published_gateway_message_injector', None)
    assert await asyncio.to_thread(read_routed_completion, **args) == first
    assert await asyncio.to_thread(admit_routed_completion, **args) == first
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('cancelled', [False, True])
async def test_retry_across_detach_keeps_one_durable_producer_admission(tmp_path, monkeypatch, cancelled):
    import threading
    from hermes_cli import plugin_cards, plugin_completions
    from gateway.session_detached import detach
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'human')
    _serve(runner, monkeypatch)
    sid = metadata['gateway_session_id']
    writing, release, second_positioned = threading.Event(), threading.Event(), asyncio.Event()
    repository_type = type(authority.persistence.admissions)
    original_admit = repository_type.admit
    writes = []

    def delayed_write(repository, **kwargs):
        if kwargs.get('request_id') == 'race':
            writes.append(kwargs['principal_id'])
            if len(writes) == 1:
                writing.set()
                assert release.wait(20), 'test did not release its owned writer'
        return original_admit(repository, **kwargs)

    class ObservedTurns(dict):
        def setdefault(self, key, default=None):
            entry = super().setdefault(key, default)
            if entry[1]:
                second_positioned.set()
            return entry

    original_resolve = plugin_completions._resolve

    def observed_resolve(*args):
        result = original_resolve(*args)
        if writes:
            second_positioned.set()
        return result

    original_schedule, futures = plugin_cards._schedule, []

    def observed_schedule(*args):
        future = original_schedule(*args)
        futures.append(future)
        return future

    monkeypatch.setattr(repository_type, 'admit', delayed_write)
    monkeypatch.setattr(plugin_completions, '_resolve', observed_resolve)
    monkeypatch.setattr(plugin_cards, '_schedule', observed_schedule)
    monkeypatch.setattr(authority, '_route_turns', ObservedTurns())
    args = dict(home=tmp_path, session_id=sid, producer_id='race', text='result')
    first = asyncio.create_task(asyncio.to_thread(admit_routed_completion, **args))
    second = None
    try:
        assert await asyncio.to_thread(writing.wait, 20)
        if cancelled:
            assert futures[0].cancel()
        detach(authority, authority.sessions[sid], sid)
        second = asyncio.create_task(asyncio.to_thread(admit_routed_completion, **args))
        # The retry either took its canonical lock place or (on the broken code)
        # resolved a new route before the first route's actual write committed.
        await asyncio.wait_for(second_positioned.wait(), 20)
    finally:
        release.set()
        results = await asyncio.gather(first, *([second] if second is not None else []), return_exceptions=True)
    assert len(results) == 2
    if cancelled:
        assert isinstance(results[0], RoutedCompletionRefusal)
        assert results[0].reason == 'admission_cancelled'
        assert results[1].status == 'admitted'
    else:
        assert results[0] == results[1]
    rows = [row for row in authority.persistence.admissions.list(session_id=sid, pending_only=False)
            if row.request_id == 'race']
    assert len(rows) == 1, [(row.admission_id, row.principal_id) for row in rows]
    assert len(writes) == 1
    assert not authority._route_turns
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_cancelled_owner_admission_is_uncertain_not_missing(tmp_path, monkeypatch):
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    original = authority.admit_automation

    async def committed_then_cancelled(*args, **kwargs):
        await original(*args, **kwargs)
        raise asyncio.CancelledError

    monkeypatch.setattr(authority, 'admit_automation', committed_then_cancelled)
    args = dict(home=tmp_path, session_id=ref.session_id, producer_id='cancelled', text='result')
    with pytest.raises(RoutedCompletionRefusal) as error:
        await asyncio.to_thread(admit_routed_completion, **args)
    assert error.value.reason == 'admission_cancelled' and error.value.kind == 'transient'
    receipt = await asyncio.to_thread(read_routed_completion, **args)
    assert receipt.status == 'admitted'
    assert await asyncio.to_thread(admit_routed_completion, **args) == receipt
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_schedule_loop_close_race_is_typed_and_closes_coroutine(tmp_path, monkeypatch):
    from hermes_cli import plugin_cards
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    original = plugin_cards._schedule
    loop = asyncio.new_event_loop()
    loop.close()

    def closed_after_lookup(runner, _loop, coro):
        return original(runner, loop, coro)

    monkeypatch.setattr(plugin_cards, '_schedule', closed_after_lookup)
    with pytest.raises(RoutedCompletionRefusal) as error:
        await asyncio.to_thread(admit_routed_completion, home=tmp_path, session_id=ref.session_id,
                                producer_id='producer', text='result')
    assert error.value.reason == 'gateway_unavailable' and error.value.kind == 'transient'
    assert not authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_missing_unavailable_off_loop_and_foreign_owner_are_distinct(tmp_path, monkeypatch):
    from pathlib import Path
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session
    runner, _authority, ref, _actor = await _local(tmp_path, monkeypatch)
    _serve(runner, monkeypatch)
    args = dict(home=tmp_path, session_id='absent', producer_id='job-final', text='done')
    missing = await asyncio.to_thread(read_routed_completion, **args)
    assert missing.status == 'missing' and missing.admission_id is None
    assert await asyncio.to_thread(admit_routed_completion, **args) == missing
    with pytest.raises(RoutedCompletionRefusal, match='off_loop_required'):
        admit_routed_completion(**dict(args, session_id=ref.session_id))
    other = tmp_path / 'other'
    other.mkdir()
    with open_persistence(profile_scope(home=other)) as store:
        seed_session(store, 'foreign', 'cli')
    with pytest.raises(RoutedCompletionRefusal, match='profile_owner_unavailable'):
        await asyncio.to_thread(admit_routed_completion, **dict(args, home=other, session_id='foreign'))
    unavailable = tmp_path / 'no-store'
    with pytest.raises(RoutedCompletionRefusal) as error:
        await asyncio.to_thread(read_routed_completion, **dict(args, home=unavailable))
    assert error.value.reason == 'storage_unavailable'
    assert not unavailable.exists()
    with pytest.raises(RoutedCompletionRefusal, match='invalid_payload'):
        read_routed_completion(**dict(args, home=Path('relative')))
    runner.session_store.close_all_db_handles()
