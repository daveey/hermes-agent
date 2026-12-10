"""Runtime worker behavior contracts."""

import time
import pytest
from tests._fixtures.persistence_sqlite.conversation._store.compression import get_compression_failure_cooldown_row, get_compression_fallback_streak, get_compression_ineffective_count, get_compression_recovery_deadline
from tests._fixtures.persistence_sqlite.workers._receipt import mutate_worker_execution
from tests.persistence_sqlite.workers._runtime_worker import worker as worker  # noqa: PLC0414 -- explicit pytest fixture export, not a redundant alias
from agent.runtime_session_store import RuntimeSessionStore
from tests._fixtures.persistence_sqlite.authority._runtime_ends import begin_runtime_epoch
from tests._fixtures.persistence_sqlite.conversation._store.sessions import create_session
from tests._fixtures.persistence_sqlite.workers._executions import register_worker_execution
from tests._fixtures.persistence_sqlite.conversation._store.sessions import end_session, get_session
from tests._fixtures.persistence_sqlite.conversation._store.messages import get_messages, get_messages_as_conversation
from persistence.core.errors import AuthorityRefusal
from agent.message_metadata import CANONICAL_ROW, DB_ROW_SNAPSHOT
from tests._fixtures.persistence_sqlite.authority._mutation import mutate_runtime_session
from tests.persistence_sqlite.workers._runtime_worker import setup_store
import json
from agent.title_generator import _persist_session_title
from persistence.conversation.sessions import MAX_TITLE_LENGTH
from tests._fixtures.persistence_sqlite.conversation._store.titles import set_session_title
from types import SimpleNamespace
from agent.turn_facade_lease import DurableTurnLease
import sqlite3
from tests._fixtures.persistence_sqlite.conversation._store.usage import auxiliary_usage_by_task


# Worker compression retains local guard and transcript contracts.
def test_guard_rollback_and_streaks_are_durable_receipts(worker):
    persistence, store = worker
    holder = persistence.holder()
    deadline = time.time() + 3600
    snapshot = store.get_compression_failure_cooldown_row('owned')
    store.record_compression_failure_cooldown('owned', deadline, 'first')
    store.record_compression_failure_cooldown('owned', deadline - 100, 'latest')
    assert get_compression_failure_cooldown_row(holder, 'owned') == {
        'session_exists': True, 'cooldown_until': deadline, 'error': 'latest'}
    store.restore_compression_failure_cooldown_row('owned', snapshot)
    assert get_compression_failure_cooldown_row(holder, 'owned') == snapshot
    store.record_compression_failure_cooldown('owned', deadline)
    store.clear_compression_failure_cooldown('owned')
    assert store.get_compression_failure_cooldown('owned') is None
    store.set_compression_fallback_streak('owned', 4)
    store.set_compression_ineffective_count('owned', 3)
    store.set_compression_recovery_deadline('owned', deadline)
    assert (get_compression_fallback_streak(holder, 'owned'), get_compression_ineffective_count(holder, 'owned'),
            get_compression_recovery_deadline(holder, 'owned')) == (4, 3, deadline)
    seq = store.journal['next_sequence']
    with pytest.raises(Exception, match='cannot restore absent'):
        mutate_worker_execution(holder, **store.scope, sequence=seq, operation='compression.cooldown.restore',
                                payload={'snapshot': {'session_exists': False, 'cooldown_until': None, 'error': None}})
    assert holder._read_one('SELECT last_sequence FROM worker_executions')[0] == seq - 1


def test_compression_lease_cannot_be_revived_or_released_by_old_holder(worker):
    persistence, store = worker
    holder = persistence.holder()
    assert store.try_acquire_compression_lock('owned', 'old')
    assert not store.try_acquire_compression_lock('owned', 'new')
    holder._write_sql('UPDATE compression_locks SET expires_at=0 WHERE session_id=?', ('owned',))
    assert store.refresh_compression_lock('owned', 'old')
    holder._write_sql('UPDATE compression_locks SET expires_at=0 WHERE session_id=?', ('owned',))
    assert store.try_acquire_compression_lock('owned', 'new')
    assert not store.refresh_compression_lock('owned', 'old')
    store.release_compression_lock('owned', 'old')
    assert store.get_compression_lock_holder('owned') == 'new'
    assert persistence.coordination.get_compression_lock_holder(session_id='owned') == 'new'
    store.release_compression_lock('owned', 'new')
    assert store.get_compression_lock_holder('owned') is None


# Compaction receipts must refresh the producer's row identities.
@pytest.mark.parametrize('rotate', [False, True])
def test_compacted_messages_keep_current_row_ids_across_repeated_compaction(backend, scope_a, tmp_path, rotate):
    holder = backend.open(scope_a).holder()
    create_session(holder, 'root', 'cli', system_prompt='PREFIX')
    epoch = begin_runtime_epoch(holder, instance_id='owner')
    scope = dict(epoch=epoch, execution_id='worker', session_id='root', generation=0)
    register_worker_execution(holder, **scope, kind='compute', adoption_secret='secret')
    store = RuntimeSessionStore(lambda method, **params: mutate_worker_execution(holder, **params),
                                scope, tmp_path / 'outbox')
    messages = [{'role': 'user', 'content': 'retained current input'}]
    store.append_messages_batch('root', messages)
    try:
        for child in ('child', 'grandchild'):
            parent = store.scope['session_id']
            old_id = messages[0]['_row_id']
            assert store.try_acquire_compression_lock(parent, 'holder')
            if rotate:
                store.publish_compression_child(parent_session_id=parent, child_session_id=child,
                    source='cli', messages=messages, system_prompt='PREFIX', compression_lock_holder='holder')
            else:
                store.archive_and_compact(parent, messages, lock_holder='holder')
            current = store.scope['session_id']
            assert messages[0]['_row_id'] != old_id
            assert holder._read_one('SELECT session_id,active FROM messages WHERE id=?',
                                    (messages[0]['_row_id'],))[:] == (current, 1)
    finally:
        store.failure = None
        store.journal['pending'] = []
        store.close()


def test_owner_minted_message_uid_round_trips_through_append_and_archive(worker):
    """The owner mints ``message_uid`` at the first insert; the worker's live dict must carry it back
    so every later archive copy re-issues the SAME logical identity (the direct writer stamps the caller's
    dict in place). Without it each compaction generation mints a fresh uid (helix4u #4)."""
    persistence, store = worker
    messages = [{'role': 'user', 'content': 'kept'}, {'role': 'assistant', 'content': 'reply'}]
    store.append_messages_batch('owned', messages)

    def stored():
        with persistence.holder()._read_ctx() as conn:
            return [r[0] for r in conn.execute(
                'SELECT message_uid FROM messages WHERE session_id=? AND active=1 ORDER BY id', ('owned',))]

    first = stored()
    assert [m.get('message_uid') for m in messages] == first and all(first)
    for _ in range(2):
        store.archive_and_compact('owned', messages, tail_count=0)
        assert stored() == first == [m['message_uid'] for m in messages]


# Compression cleanup keeps physical and logical lease identities separate.
def test_rotation_cleanup_releases_only_its_original_compression_holder(worker):
    persistence, store = worker
    assert store.try_acquire_compression_lock('owned', 'holder')
    store.publish_compression_child(parent_session_id='owned', child_session_id='child', source='cli',
        messages=[{'role': 'assistant', 'content': 'summary'}], compression_lock_holder='holder')
    store.release_compression_lock('owned', 'wrong')
    assert persistence.coordination.get_compression_lock_holder(session_id='owned') == 'holder'
    store.release_compression_lock('owned', 'holder')
    assert persistence.coordination.get_compression_lock_holder(session_id='owned') is None


def test_reopen_orphaned_parent_does_not_steal_live_or_published_continuations(worker):
    persistence, store = worker
    holder = persistence.holder()
    end_session(holder, 'owned', 'compression')
    assert store.try_acquire_compression_lock('owned', 'holder')
    assert not store.reopen_orphaned_compression_session('owned')
    holder._write_sql('UPDATE compression_locks SET expires_at=0 WHERE session_id=?', ('owned',))
    assert store.reopen_orphaned_compression_session('owned')
    assert get_session(holder, 'owned')['ended_at'] is None
    assert not store.refresh_compression_lock('owned', 'holder')
    end_session(holder, 'owned', 'compression')
    create_session(holder, 'published', 'cli', parent_session_id='owned')
    assert not store.reopen_orphaned_compression_session('owned')
    assert get_session(holder, 'owned')['end_reason'] == 'compression'


# Compression's pre-publication flush uses the ordinary annotated append helper.
def test_compression_flush_returns_canonical_annotations_and_keeps_turn_guard(worker):
    persistence, store = worker
    holder = persistence.holder()
    assert store.try_acquire_session_turn_lease('owned', 'turn')
    assert store.try_acquire_compression_lock('owned', 'compression')
    rows = [{'role': 'user', 'content': 'accepted', 'api_content': ' original wire ',
             'display_metadata': {'_accepted_input_id': 'input'}}]
    assert store.append_messages_batch('owned', rows, compression_lock_holder='compression',
        turn_lease_holder='turn', turn_lease_ttl_seconds=42) == 1
    assert rows[0]['_row_id'] == get_messages_as_conversation(holder, 'owned', include_row_ids=True)[0]['_row_id']
    assert get_messages_as_conversation(holder, 'owned')[0]['api_content'] == ' original wire '
    import pytest
    from tests._fixtures.persistence_sqlite.workers._receipt import mutate_worker_execution
    with pytest.raises(Exception, match='lease'):
        mutate_worker_execution(holder, **store.scope, sequence=store.journal['next_sequence'],
            operation='compression.append', payload=dict(messages=[{'role': 'assistant', 'content': 'stale'}],
                compression_lock_holder='compression', turn_lease_holder='stale', turn_lease_ttl_seconds=42))
    assert len(get_messages(holder, 'owned')) == 1


# Worker receipts cover the real transcript serializer, not a text-only substitute.
def test_structured_worker_receipts_are_atomic_and_scoped(backend, scope_a):
    from tests._fixtures.persistence_sqlite.workers import _receipt as runtime
    assert callable(getattr(runtime, 'mutate_worker_execution', None))
    holder = backend.open(scope_a).holder()
    create_session(holder, 'assigned', 'cli')
    create_session(holder, 'foreign', 'cli')
    epoch = begin_runtime_epoch(holder, instance_id='owner')
    register_worker_execution(holder, epoch=epoch, execution_id='worker', session_id='assigned',
                              generation=0, kind='compute', adoption_secret='private')
    scope = dict(epoch=epoch, execution_id='worker', session_id='assigned', generation=0)
    def apply(seq, op, payload, **overrides):
        return runtime.mutate_worker_execution(holder, **(scope | overrides), sequence=seq,
                                               operation=op, payload=payload)
    assert apply(1, 'turn.acquire', {'holder': 'worker-lease', 'ttl_seconds': 300})['value']
    messages = [
        {'role': 'user', 'content': [{'type': 'text', 'text': 'hello\ud800'}], 'api_content': 'wire'},
        {'role': 'assistant', 'content': None, 'reasoning': 'private reason',
         'tool_calls': [{'id': 'call1', 'type': 'function', 'function': {'name': 'terminal', 'arguments': '{}'}}]},
        {'role': 'tool', 'content': 'tool-marker', 'tool_call_id': 'call1', 'tool_name': 'terminal'},
    ]
    payload = {'messages': messages, 'turn_lease_holder': 'worker-lease'}
    receipt = apply(2, 'transcript.append', payload)
    assert receipt['count'] == 3
    assert all(m['_row_id'] > 0 for m in receipt['annotations'])
    assert apply(2, 'transcript.append', payload) == receipt
    with pytest.raises(AuthorityRefusal, match='admission_conflict'):
        apply(2, 'transcript.append', {'messages': [{'role': 'user', 'content': 'different'}]})
    with pytest.raises(AuthorityRefusal, match='permission_denied'):
        apply(3, 'transcript.append', payload, session_id='foreign')
    with pytest.raises(AuthorityRefusal, match='stale_generation'):
        apply(3, 'transcript.append', payload, generation=1)
    assert len(get_messages(holder, 'assigned')) == 3
    stored = get_messages(holder, 'assigned')
    assert stored[1]['reasoning'] == 'private reason'
    assert stored[2]['tool_call_id'] == 'call1'
    assert stored[2]['content'] == 'tool-marker'
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        apply(3, 'SQL', {'sql': 'DELETE FROM messages'})
    assert apply(3, 'turn.renew', {'holder': 'worker-lease', 'ttl_seconds': 300})['value']
    # The worker releases its turn lease through ``turn.cleanup`` on its own session.
    assert apply(4, 'turn.cleanup', {'target': 'assigned', 'holder': 'worker-lease'}) == {'released': True}
    assistant = {'role': 'assistant', 'content': [{'type': 'text', 'text': 'canonical winner\ud800'}]}
    winner = apply(5, 'transcript.append', {'messages': [assistant]})
    repaired = apply(6, 'transcript.append', {'messages': [{'role': 'assistant',
        'content': 'loser', '_row_id': winner['annotations'][0]['_row_id']}]})
    assert repaired['count'] == 0
    adopted = repaired['annotations'][0]
    assert adopted[CANONICAL_ROW]['content'] == assistant['content']
    assert adopted[DB_ROW_SNAPSHOT] and adopted['_row_id'] == winner['annotations'][0]['_row_id']
    terminal = apply(7, 'execution.finish', {})
    assert terminal['status'] == 'terminal'
    assert apply(7, 'execution.finish', {}) == terminal
    with pytest.raises(AuthorityRefusal, match='stale_generation'):
        apply(8, 'usage.main', {'input_tokens': 1})


# Worker read receipts leave the session CAS fence where a client last saw it.
def test_worker_reads_keep_revision_and_writes_still_advance_it(backend, scope_a, tmp_path):
    holder, store, scope = setup_store(backend.open(scope_a), tmp_path)
    try:
        store.append_messages_batch('owned', [{'role': 'user', 'content': 'hello'}])
        seen = get_session(holder, 'owned')['runtime_revision']
        store.get_session('owned')
        store.session_lifecycle_statuses(['owned'])
        store.get_messages_as_conversation('owned')
        store.get_compression_tip('owned')
        assert get_session(holder, 'owned')['runtime_revision'] == seen
        # A client mutation built on the pre-read revision is not refused by those reads.
        result, _, _ = mutate_runtime_session(holder, epoch=scope['epoch'], principal_id='client', session_id='owned',
                                              request_id='rename', expected_revision=seen,
                                              operation='rename', payload={'title': 'renamed'})
        assert result['revision'] == seen + 1
        store.touch_session_activity('owned', description='working')
        assert get_session(holder, 'owned')['runtime_revision'] == seen + 2
        store.finish()
        assert get_session(holder, 'owned')['runtime_revision'] == seen + 3
    finally:
        store.close()


# Worker rotation carries automation in the publication transaction.
def test_publication_moves_automation_once_and_preserves_cleared_controls(worker):
    persistence, store = worker
    meta = persistence.state_meta
    values = {'goal': {'goal': 'retain objective', 'status': 'paused'},
              'loop': {'prompt': 'retain loop', 'status': 'active', 'interval_seconds': 60},
              'heartbeat': {'status': 'active', 'interval_seconds': 120}}
    for family, value in values.items():
        meta.set(f'{family}:owned', json.dumps(value))
    assert store.try_acquire_compression_lock('owned', 'compressor')
    store.publish_compression_child(parent_session_id='owned', child_session_id='child', source='cli',
        messages=[{'role': 'assistant', 'content': 'summary'}], compression_lock_holder='compressor')
    for family, value in values.items():
        raw = meta.get(f'{family}:child')
        assert raw is not None, family
        assert json.loads(raw)['status'] == value['status']
        assert json.loads(meta.get(f'{family}:owned'))['status'] == 'cleared'
    assert json.loads(meta.get('goal:child'))['goal'] == values['goal']['goal']
    assert json.loads(meta.get('loop:child'))['prompt'] == values['loop']['prompt']


# Expected title conflicts are committed outcomes, not failed persistence.
def test_worker_title_collision_can_dedupe_without_poisoning_persistence(backend, scope_a, tmp_path):
    holder, store, scope = setup_store(backend.open(scope_a), tmp_path)
    try:
        set_session_title(holder, 'foreign', 'shared-title')
        # Call the real consumer: it catches ValueError, gets a suffix, then retries.
        assert _persist_session_title(store, 'owned', 'shared-title', source='llm') == 'shared-title #2'
        assert get_session(holder, 'owned')['title_source'] == 'llm'
        assert get_session(holder, 'foreign')['title'] == 'shared-title'
        with pytest.raises(ValueError):
            store.set_session_title('owned', 'x' * (MAX_TITLE_LENGTH + 1))
        with pytest.raises(ValueError):
            store.set_session_title_source('owned', 'invalid')
        assert store.append_messages_batch('owned', [{'role': 'assistant', 'content': 'still-running'}]) == 1
        # An unrelated title query is not an execution capability.
        with pytest.raises(AuthorityRefusal, match='permission_denied'):
            mutate_worker_execution(holder, **scope, sequence=store.journal['next_sequence'],
                                    operation='session.next_title', payload={'base_title': 'unrelated'})
        assert store.finish()['status'] == 'terminal'
    finally:
        store.close()


# Logical turn cleanup remains holder-fenced after physical rotation.
def test_admitted_parent_lease_releases_after_rotation_without_stealing_successor(worker):
    persistence, store = worker
    holder = persistence.holder()
    agent = SimpleNamespace(session_id='owned', _active_session_turn_lease_holder='original')
    assert store.try_acquire_session_turn_lease('owned', 'original')
    lease = DurableTurnLease(agent, store, 'owned', 'original')
    assert store.try_acquire_compression_lock('owned', 'compressor')
    store.publish_compression_child(parent_session_id='owned', child_session_id='child', source='cli',
        messages=[{'role': 'assistant', 'content': 'summary'}], compression_lock_holder='compressor')
    agent.session_id = 'child'
    lease.release()
    assert holder._read_one('SELECT COUNT(*) FROM session_turn_leases')[0] == 0
    assert store.try_acquire_session_turn_lease('child', 'successor')
    lease.release()
    assert holder._read_one('SELECT holder FROM session_turn_leases')[0] == 'successor'
    with pytest.raises(Exception, match='permission_denied'):
        mutate_worker_execution(holder, **store.scope, sequence=store.journal['next_sequence'],
            operation='turn.cleanup', payload={'target': 'foreign', 'holder': 'successor'})
    assert holder._read_one('SELECT holder FROM session_turn_leases')[0] == 'successor'
    store.release_session_turn_lease('child', 'successor')


def test_usage_receipt_includes_route_rows_and_rolls_back_on_receipt_failure(backend, scope_a):
    holder = backend.open(scope_a).holder()
    create_session(holder, 's', 'cli')
    epoch = begin_runtime_epoch(holder, instance_id='owner')
    scope = dict(epoch=epoch, execution_id='w', session_id='s', generation=0)
    register_worker_execution(holder, **scope, kind='compute', adoption_secret='private')
    payload = {'input_tokens': 13, 'output_tokens': 7, 'api_call_count': 1,
               'model': 'model-a', 'billing_provider': 'provider', 'estimated_cost_usd': 0.25}
    args = dict(**scope, sequence=1, operation='usage.main', payload=payload)
    receipt = mutate_worker_execution(holder, **args)
    assert mutate_worker_execution(holder, **args) == receipt
    assert get_session(holder, 's')['input_tokens'] == 13
    with holder._read_ctx() as conn:
        assert conn.execute('SELECT input_tokens FROM session_model_usage').fetchone()[0] == 13
    holder._execute_write(lambda c: c.execute("CREATE TRIGGER deny_receipt BEFORE INSERT ON worker_receipts BEGIN SELECT RAISE(ABORT, 'deny receipt'); END"))
    with pytest.raises(sqlite3.IntegrityError, match='deny receipt'):
        mutate_worker_execution(holder, **(args | {'sequence': 2}))
    assert get_session(holder, 's')['input_tokens'] == 13
    holder._execute_write(lambda c: c.execute('DROP TRIGGER deny_receipt'))
    aux = dict(**scope, sequence=2, operation='usage.auxiliary',
               payload={'task': 'compression', 'model': 'aux', 'input_tokens': 3})
    mutate_worker_execution(holder, **aux)
    mutate_worker_execution(holder, **aux)
    assert get_session(holder, 's')['input_tokens'] == 13
    with holder._read_ctx() as conn:
        assert conn.execute("SELECT input_tokens FROM session_model_usage WHERE task='compression'").fetchone()[0] == 3
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        mutate_worker_execution(holder, **(args | {'sequence': 3, 'payload': {'input_tokens': -1}}))


def test_worker_voice_turn_usage_counts_but_never_rewrites_the_session_route(backend, scope_a):
    """A managed worker's per-turn route (``task``) reaches the owner: totals count, the
    session's recorded model stays the one the user picked, and the per-task row is kept."""
    holder = backend.open(scope_a).holder()
    create_session(holder, 's', 'cli', model='main-model')
    epoch = begin_runtime_epoch(holder, instance_id='owner')
    scope = dict(epoch=epoch, execution_id='w', session_id='s', generation=0)
    register_worker_execution(holder, **scope, kind='compute', adoption_secret='private')
    payload = {'input_tokens': 10, 'api_call_count': 1, 'model': 'voice-model',
               'billing_provider': 'voicep', 'task': 'voice_chat'}
    mutate_worker_execution(holder, **scope, sequence=1, operation='usage.main', payload=payload)
    row = get_session(holder, 's')
    assert (row['input_tokens'], row['model']) == (10, 'main-model')
    assert auxiliary_usage_by_task(holder, 's')['voice_chat']['input_tokens'] == 10
