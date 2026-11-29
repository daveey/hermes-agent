"""Real sync application preserves summary-first and deferred accounting evidence. [daveey]"""
import json
from dataclasses import replace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_sync as sync
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_usage_accounting import pending
from tests.gateway import test_usage_source_seal as source_seal

legacy_running = source_seal.legacy_running
running = source_seal.running
complete_execution = source_seal.complete_execution
_finish = source_seal._finish


@pytest.fixture
def delivered(running, tmp_path, request):
    complete_execution(running, 1000)
    _finish(running)
    path, binding, _ = running
    target = tmp_path / 'receiver.db'
    with connect_closing(path) as source, connect_closing(target) as receiver:
        from hermes_cli.kanban_sync_client import ensure_identity
        sync.install_or_remove(receiver, str(target))
        ensure_identity(receiver, 'default', 'receiver')
        # Real pickup projection of the actual source result and complete rows.
        from hermes_cli.kanban_worker_node import _changes_for
        card = source.execute('SELECT * FROM tasks WHERE id=?', (binding['task_id'],)).fetchone()
        changes = _changes_for(source, binding['task_id'], card)
        # Source-local rows have no origin column until the authenticated feed
        # stamps them. The pickup projection above is from a primary, not replica.
        changes = [replace(c, origin_gateway='fixture-owner') if c.table == 'task_events' else c for c in changes]
        summary = [c for c in changes if c.fields.get('kind') == 'worker_result'][-1]
        before = [c for c in changes if c.fields.get('kind') not in ('worker_result', 'usage_run_sealed')]
        if getattr(request, 'param', False):
            before = [replace(c, fields=dict(c.fields, status='running', ended_at=None)) if c.table == 'task_runs' else c for c in before]
        sync.apply_remote_changes(receiver, before, new_cursor=len(changes), observers=False)
    return target, binding['task_id'], summary, changes


def apply(path, changes, cursor=999):
    with connect_closing(path) as conn:
        return sync.apply_remote_changes(conn, changes, new_cursor=cursor, observers=False)


def test_summary_before_standalone_seal_and_duplicate_delivery(delivered):
    path, task, summary, changes = delivered
    apply(path, [summary])
    apply(path, [summary])
    with connect_closing(path) as conn:
        assert pending(conn, task) == []
        assert conn.execute("SELECT count(*) FROM task_events WHERE kind='usage_run_sealed'").fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM task_events WHERE uid=?', (summary.uid,)).fetchone()[0] == 1
    apply(path, [c for c in changes if c.fields.get('kind') == 'usage_run_sealed'])
    with connect_closing(path) as conn:
        assert pending(conn, task) == []


def test_changed_immutable_summary_retained_not_overwritten(delivered):
    path, task, summary, _ = delivered
    apply(path, [summary])
    payload = json.loads(summary.fields['payload'])
    payload['usage']['cache_read_tokens'] = 2
    changed = replace(summary, fields=dict(summary.fields, payload=json.dumps(payload)))
    apply(path, [changed], 1000)
    with connect_closing(path) as conn:
        assert json.loads(conn.execute('SELECT payload FROM task_events WHERE uid=?', (summary.uid,)).fetchone()[0])['usage']['cache_read_tokens'] == 1000
        assert conn.execute("SELECT reason FROM usage_sync_retained").fetchone()[0] == 'conflict'
        assert sync.sync_state(conn)['cursor'] == 1000
        from hermes_cli.kanban_usage_ingress_schema import pending as retained
        assert retained(conn, task)


@pytest.mark.parametrize('delivered', [True], indirect=True)
def test_missing_closure_retains_and_replays_after_reopen(delivered):
    path, task, summary, changes = delivered
    apply(path, [summary])
    with connect_closing(path) as conn:
        assert not conn.execute('SELECT 1 FROM task_events WHERE uid=?', (summary.uid,)).fetchone()
        assert conn.execute('SELECT reason FROM usage_sync_retained').fetchone()[0] == 'dependency'
    apply(path, [c for c in changes if c.table == 'task_runs'])
    with connect_closing(path) as conn:
        assert pending(conn, task) == []
        assert conn.execute('SELECT count(*) FROM usage_sync_replayed').fetchone()[0] == 1
        assert conn.execute('SELECT origin_gateway FROM task_events WHERE uid=?', (summary.uid,)).fetchone()[0] == summary.origin_gateway


def partial(summary, **usage):
    value = json.loads(summary.fields['payload'])
    value.pop('usage_seal')
    value.update(usage=usage, usage_final=False, usage_no_turn=False)
    return replace(summary, uid=sync.uuid7(), fields=dict(summary.fields, payload=json.dumps(value)))


def test_fractional_cost_partial_is_not_invalid(delivered):
    path, _, summary, _ = delivered
    result = partial(summary, cost_usd=0.125, cache_read_tokens=50)
    apply(path, [result])
    with connect_closing(path) as conn:
        assert conn.execute('SELECT 1 FROM task_events WHERE uid=?', (result.uid,)).fetchone()
        assert not conn.execute('SELECT 1 FROM usage_sync_retained').fetchone()


@pytest.mark.parametrize('partial_first', [True, False])
def test_partial_above_final_is_retained_in_either_order(delivered, partial_first):
    path, task, summary, _ = delivered
    lower = partial(summary, cache_read_tokens=1001)
    apply(path, [lower, summary] if partial_first else [summary, lower])
    with connect_closing(path) as conn:
        from hermes_cli.kanban_usage_ingress_schema import pending as retained
        assert retained(conn, task)


@pytest.mark.parametrize('mutation', ['delete', 'kind', 'task'])
def test_binding_and_original_subject_cannot_escape_conflict(delivered, mutation):
    path, task, summary, changes = delivered
    binding = next(c for c in changes if c.fields.get('kind') == 'worker_bound')
    apply(path, [summary])
    if mutation == 'task':
        change = replace(summary, fields=dict(summary.fields, task_id='different-task'))
    else:
        change = replace(binding, op='delete', fields={}) if mutation == 'delete' else replace(binding, fields=dict(binding.fields, kind='commented'))
    apply(path, [change])
    with connect_closing(path) as conn:
        from hermes_cli.kanban_usage_ingress_schema import pending as retained
        assert retained(conn, task)
        if mutation == 'task':
            assert retained(conn, 'different-task')
        else:
            assert conn.execute('SELECT kind FROM task_events WHERE uid=?', (binding.uid,)).fetchone()[0] == 'worker_bound'


def test_sql_replace_cannot_rewrite_retained_evidence(delivered):
    import sqlite3
    path, _, summary, _ = delivered
    apply(path, [replace(summary, origin_gateway='wrong-source')])
    with connect_closing(path) as conn:
        with pytest.raises(sqlite3.IntegrityError, match='usage retention immutable'):
            conn.execute("INSERT OR REPLACE INTO usage_sync_retained SELECT origin,event_uid,wire_digest,task_id,run_uid,wire,'dependency',observed_at FROM usage_sync_retained")


@pytest.mark.parametrize('lane', ['ready', 'review'])
def test_retained_conflict_holds_real_claims_and_pickup_even_observe(delivered, lane):
    path, task, summary, _ = delivered
    apply(path, [replace(summary, origin_gateway='different-source')])
    with connect_closing(path) as conn:
        with kb.write_txn(conn):
            conn.execute('UPDATE tasks SET status=?,current_run_id=NULL,claim_lock=NULL WHERE id=?', (lane, task))
        claim = kb.claim_task if lane == 'ready' else kb.claim_review_task
        assert claim(conn, task) is None
        assert sync.pop_claim_deferral(task) == 'usage_accounting_pending'
        from hermes_cli.kanban_worker_node import _usage_pending
        card = conn.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
        assert _usage_pending(conn, card)[1][0] == 'usage_accounting_pending'
        neighbor = kb.create_task(conn, title='healthy neighbor', assignee='default')
        assert kb.claim_task(conn, neighbor) is not None
        # Independent decision retains precedence; ingress cannot waive it.
        with kb.write_txn(conn):
            kb._append_event(conn, task, 'spend_budget_triaged', {'reason': 'independent decision'})
        assert claim(conn, task) is None
        assert sync.pop_claim_deferral(task) == 'decision_pending'


def test_cursor_and_retention_roll_back_together(delivered):
    path, task, summary, _ = delivered
    from hermes_cli.kanban_usage_ingress_schema import pending as retained
    with connect_closing(path) as conn:
        before = sync.sync_state(conn)['cursor']
    invalid = replace(summary, origin_gateway='unbound-source')
    malformed_next = replace(summary, table='not_a_synced_table')
    with pytest.raises(ValueError, match='unknown table'):
        apply(path, [invalid, malformed_next], 777)
    with connect_closing(path) as conn:
        assert sync.sync_state(conn)['cursor'] == before
        assert not retained(conn, task)
        assert not conn.execute('SELECT 1 FROM task_events WHERE uid=?', (summary.uid,)).fetchone()
    apply(path, [invalid], 777)
    with connect_closing(path) as conn:
        assert retained(conn, task)
        assert sync.sync_state(conn)['cursor'] == 777


def test_exact_row_context_is_neither_reusable_nor_inherited_by_other_connection(delivered):
    from hermes_cli.kanban_usage_ingress import projection
    import sqlite3
    path, _, summary, _ = delivered
    with connect_closing(path) as conn, connect_closing(path) as other:
        with kb.write_txn(conn):
            with pytest.raises(RuntimeError, match='injected insert failure'):
                with projection(conn, summary) as accepted:
                    assert accepted
                    from hermes_cli.kanban_usage_summary_guard import source_authorized
                    rid = conn.execute('SELECT id FROM task_runs WHERE uid=?', (summary.fields['run_uid'],)).fetchone()[0]
                    args = (summary.uid, summary.fields['task_id'], rid, 'worker_result', summary.fields['payload'], summary.origin_gateway)
                    assert source_authorized(conn, *args) == 1
                    assert source_authorized(other, *args) == 0
                    assert source_authorized(conn, 'other-uid', *args[1:]) == 0
                    from hermes_state_runtime import RuntimeStoreError
                    with pytest.raises(RuntimeStoreError, match='usage_ingress_context_invalid'):
                        with projection(conn, summary):
                            pass
                    raise RuntimeError('injected insert failure')
            assert source_authorized(conn, *args) == 0
            with pytest.raises(sqlite3.IntegrityError, match='usage cumulative seal required'):
                conn.execute('INSERT INTO task_events(uid,task_id,run_id,kind,payload,origin_gateway,created_at) VALUES(?,?,?,?,?,?,0)', args)


def test_late_different_root_and_detail_are_durable_conflicts(delivered):
    from hermes_cli.kanban_usage_ingress_schema import pending as retained
    path, task, summary, changes = delivered
    apply(path, [summary])
    conflicting = replace(summary, uid=sync.uuid7(), fields=dict(summary.fields, payload=summary.fields['payload'].replace('1000', '1001')))
    detail = next(c for c in changes if c.fields.get('kind') == 'usage_request_observed')
    apply(path, [conflicting, replace(detail, fields=dict(detail.fields, payload='{}'))])
    with connect_closing(path) as conn:
        assert len(retained(conn, task)) == 2
        assert conn.execute('SELECT count(*) FROM task_events WHERE uid=?', (summary.uid,)).fetchone()[0] == 1


def test_retention_is_append_only_and_old_writer_cannot_insert(delivered):
    import sqlite3
    path, _, summary, _ = delivered
    apply(path, [replace(summary, origin_gateway='wrong-source')])
    with connect_closing(path) as conn:
        for sql in ("UPDATE usage_sync_retained SET reason='dependency'", 'DELETE FROM usage_sync_retained'):
            with pytest.raises(sqlite3.IntegrityError, match='usage retention immutable'):
                conn.execute(sql)
    with sqlite3.connect(path) as old:
        with pytest.raises(sqlite3.OperationalError, match='hermes_usage_protocol'):
            old.execute("INSERT INTO usage_sync_retained SELECT origin,event_uid,'changed',task_id,run_uid,wire,reason,observed_at FROM usage_sync_retained")


@pytest.mark.parametrize('delivered', [True], indirect=True)
def test_idle_feed_replays_persisted_dependency_after_startup(delivered, monkeypatch):
    from hermes_cli import kanban_usage_ingress as ingress
    from hermes_cli.kanban_usage_ingress_schema import pending as retained
    from hermes_cli import kanban_sync_client as client
    path, task, summary, changes = delivered
    apply(path, [summary])
    # Fault at post-import dependency hook; not SIGKILL/owner reconstruction.
    with monkeypatch.context() as patch:
        patch.setattr(ingress, 'replay', lambda *args: None)
        apply(path, [c for c in changes if c.table == 'task_runs'])
    class IdleFeed:
        def changes(self, board, cursor, **kwargs):
            return dict(changes=[], next=cursor, more=False, head=cursor)
    with connect_closing(path) as conn:
        client.pull(conn, IdleFeed(), 'default', observers=False)
        assert not retained(conn, task)
        assert pending(conn, task) == []


@pytest.mark.parametrize('delivered', [True], indirect=True)
def test_idle_unresolved_dependency_does_not_open_write_transaction(delivered, monkeypatch):
    from hermes_cli import kanban_sync_client as client
    path, _, summary, _ = delivered
    apply(path, [summary])
    class IdleFeed:
        def changes(self, board, cursor, **kwargs):
            return dict(changes=[], next=cursor, more=False, head=cursor)
    with connect_closing(path) as conn:
        calls = []
        from hermes_cli import kanban_sync_apply_budget as budget
        original = budget.apply_page
        def observed(*args, **kwargs):
            calls.append(True)
            return original(*args, **kwargs)
        monkeypatch.setattr(budget, 'apply_page', observed)
        writes = conn.total_changes
        for _ in range(3):
            client.pull(conn, IdleFeed(), 'default', observers=False)
        assert calls == []
        assert conn.total_changes == writes


@pytest.mark.parametrize('lane', ['ready', 'review'])
def test_modern_missing_result_holds_real_admission_even_observe(delivered, lane):
    from hermes_cli.kanban_usage_accounting import enforced
    path, task, _, _ = delivered
    with connect_closing(path) as conn:
        assert enforced(conn, task, {'kanban': {'usage_accounting': {'mode': 'observe'}}})
        with kb.write_txn(conn):
            conn.execute('UPDATE tasks SET status=?,current_run_id=NULL,claim_lock=NULL WHERE id=?', (lane, task))
        claim = kb.claim_task if lane == 'ready' else kb.claim_review_task
        assert claim(conn, task) is None
        assert sync.pop_claim_deferral(task) == 'usage_accounting_pending'
