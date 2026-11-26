"""Issuer integration over disposable native/board SQLite, not live authority. [daveey]

Owning-chat and original-request lookup are explicit external-adapter doubles.
Native discovery, SELECT reservation, board transaction, certificates and writer
are real. Handcrafted native fixture is NOT ActionStore producer coverage.
"""
import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_usage_certificate as cert
from hermes_cli import kanban_usage_disposition as issuer
from hermes_cli import kanban_usage_disposition_source as source
from hermes_cli import kanban_usage_selection as selection
from hermes_cli.kanban_selfwork_exception import TARGET, Refused
from hermes_cli.kanban_selfwork_local_source import digest
from tests.hermes_cli import test_kanban_usage_disposition_claim as claims
from tests.hermes_cli import test_kanban_usage_native_reservation as reservations

kanban_home = claims.kanban_home
svc = claims.svc
gws = claims.gws
prior = claims.prior
native = reservations.native
real_authority = issuer._authority


@pytest.fixture
def issuance(prior, native, monkeypatch):
    hub, _, selected, _, _, _ = prior
    hub.enter()
    path, _, op, snapshot = native
    frozen = op['intent']['request']
    frozen['title'] = 'Ratify exact historical selection?'
    frozen['choices'] = [dict(effect='answer', id=f'card-{i}', label=c['label'])
                         for i,c in enumerate(source._CHOICES)]
    snapshot['task'] = TARGET.owner_task
    snapshot['ask'] = dict(choices=source._CHOICES, scope=source.ask_scope(selected))
    op['binding'] = source.binding(frozen)
    op['decision']['revisionText'] = source._CHOICES[0]['label']
    op['intent']['revisionText'] = source._CHOICES[0]['label']
    op['receipt'].update(task=TARGET.owner_task, value='ratify_scoped_unknown',
                         fingerprint=digest([op['intent'], op['decision']]))
    with sqlite3.connect(path) as conn:
        conn.execute('UPDATE operations SET body=?', (json.dumps(op),))
        conn.execute('UPDATE kanban_projections SET task=?,request=?,snapshot=?',
                     (TARGET.owner_task, json.dumps(frozen), json.dumps(snapshot)))
        conn.execute('UPDATE revisions SET body=?', (json.dumps(frozen),))
    # Source discovery runtime is already set by reservations.native; do not
    # re-enter a gateway after this point (that would replace HERMES_HOME).
    from hermes_cli import kanban_db_sync as sync
    with monkeypatch.context() as patch:
        patch.setattr(sync, 'new_task_id', lambda conn: TARGET.owner_task)
        kb.create_task(hub.conn, title='fixture accounting coordinator', assignee='default')
    actor = dict(gateway='hub', profile='default', session='coordinator-chat', ownership_link_uid='fixture-link')
    monkeypatch.setattr(issuer, '_authority', lambda conn: dict(actor))
    monkeypatch.setattr(issuer, '_original', lambda: None)
    monkeypatch.setattr(issuer, 'time', SimpleNamespace(time=lambda: selection.EXPIRES-100))
    return hub, selected, path, actor


def test_ratify_activate_are_idempotent_permission_only(issuance):
    hub, selected, path, _ = issuance
    before = reservations.rows(path)
    result = issuer.ratify(hub.conn, selected)
    assert result['applied']
    retry = issuer.ratify(hub.conn, selected)
    assert not retry['applied'] and retry['ratification_event_uid'] == result['ratification_event_uid']
    active = issuer.activate(hub.conn, result['ratification_event_uid'])
    assert active['applied']
    again = issuer.activate(hub.conn, result['ratification_event_uid'])
    assert not again['applied'] and again['event_uids'] == active['event_uids']
    assert reservations.rows(path) == before
    assert not hub.conn.in_transaction
    assert hub.conn.execute("SELECT count(*) FROM task_events WHERE kind='worker_result'").fetchone()[0] == 0
    task = next(iter(selected['tasks']))
    from hermes_cli import kanban_usage_accounting as accounting
    assert accounting.pending(hub.conn, task)
    assert kb.get_task(hub.conn, task).status == 'ready'


def test_status_recovers_committed_target_map_without_reissuing_after_withdrawal(issuance, monkeypatch, capsys):
    from contextlib import nullcontext
    from hermes_cli import kanban_db_connect as connections
    hub, selected, path, _ = issuance
    ratified = issuer.ratify(hub.conn, selected)
    active = issuer.activate(hub.conn, ratified['ratification_event_uid'])
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE requests SET state='withdrawn'")
    # A lost reply is recovered by reading the committed audit, never by treating
    # the withdrawn native request as a fresh authorization or changing markers.
    before = hub.conn.total_changes
    monkeypatch.setattr(connections, 'connect_closing', lambda: nullcontext(hub.conn))
    assert issuer.main(['status']) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed['admission_authority'] is False
    assert observed['ratifications'] == [ratified['ratification_event_uid']]
    assert len(observed['activation_audits']) == 1
    audit = observed['activation_audits'][0]
    assert audit['audit_event_uid'] == active['audit_uid']
    assert audit['recorded']['event_uids'] == active['event_uids']
    assert hub.conn.total_changes == before
    assert not hub.conn.in_transaction


def test_activate_recovers_committed_withdrawal_without_authority_or_writes(issuance):
    hub, selected, path, _ = issuance
    ratified = issuer.ratify(hub.conn, selected)
    active = issuer.activate(hub.conn, ratified['ratification_event_uid'])
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE requests SET state='withdrawn'")
    before = hub.conn.total_changes
    recovered = issuer.activate(hub.conn, ratified['ratification_event_uid'])
    assert recovered == dict(applied=False, policy_id=active['policy_id'],
                            event_uids=active['event_uids'], audit_uid=active['audit_uid'],
                            status='already_committed_authority_now_withdrawn', admission_authority=False)
    assert hub.conn.total_changes == before
    assert not hub.conn.in_transaction


@pytest.mark.parametrize('corruption', ['missing_target', 'missing_audit', 'changed_map', 'changed_ratifier', 'changed_source'])
def test_withdrawn_recovery_never_repairs_or_accepts_incomplete_commit(issuance, monkeypatch, corruption):
    hub, selected, path, actor = issuance
    ratified = issuer.ratify(hub.conn, selected)
    active = issuer.activate(hub.conn, ratified['ratification_event_uid'])
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE requests SET state='withdrawn'")
    def change_source():
        # Validated operation identity is part of the immutable source binding.
        with sqlite3.connect(path) as native_conn:
            op = json.loads(native_conn.execute('SELECT body FROM operations').fetchone()[0])
            op['recordedAt'] = 'changed-time'
            native_conn.execute('UPDATE operations SET body=?', (json.dumps(op),))
    raw = hub.conn.execute('SELECT payload FROM task_events WHERE uid=?', (active['audit_uid'],)).fetchone()[0]
    audit = dict(json.loads(raw), event_uids={})
    mutations = dict(
        missing_target=lambda: hub.conn.execute('DELETE FROM task_events WHERE uid=?', (next(iter(active['event_uids'].values())),)),
        missing_audit=lambda: hub.conn.execute('DELETE FROM task_events WHERE uid=?', (active['audit_uid'],)),
        changed_map=lambda: hub.conn.execute('UPDATE task_events SET payload=? WHERE uid=?', (json.dumps(audit), active['audit_uid'])),
        changed_ratifier=lambda: monkeypatch.setattr(issuer, '_authority', lambda conn: dict(actor, session='other-chat')),
        changed_source=change_source)
    with kb.write_txn(hub.conn):
        mutations[corruption]()
    before = hub.conn.total_changes
    with pytest.raises(Refused):
        issuer.activate(hub.conn, ratified['ratification_event_uid'])
    assert hub.conn.total_changes == before
    assert not hub.conn.in_transaction


def test_native_withdrawal_before_ratify_leaves_no_event(issuance):
    hub, selected, path, _ = issuance
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE requests SET state='withdrawn'")
    with pytest.raises(Refused, match='native_request_revision_changed'):
        issuer.ratify(hub.conn, selected)
    assert issuer._events(hub.conn, TARGET.owner_task, cert.RATIFIED) == []


def test_native_withdrawal_between_ratify_and_activate_leaves_no_permission(issuance):
    hub, selected, path, _ = issuance
    result = issuer.ratify(hub.conn, selected)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE requests SET state='withdrawn'")
    with pytest.raises(Refused, match='native_request_revision_changed'):
        issuer.activate(hub.conn, result['ratification_event_uid'])
    assert issuer._events(hub.conn, next(iter(selected['tasks'])), cert.ACTIVATED) == []


def test_activation_failure_rolls_back_all_target_and_audit_rows(issuance, monkeypatch):
    hub, selected, _, _ = issuance
    result = issuer.ratify(hub.conn, selected)
    append = issuer._append
    def fail(conn, task, kind, value):
        uid = append(conn, task, kind, value)
        if kind == cert.AUDIT:
            raise RuntimeError('fixture process interruption before COMMIT')
        return uid
    monkeypatch.setattr(issuer, '_append', fail)
    with pytest.raises(RuntimeError, match='fixture process interruption'):
        issuer.activate(hub.conn, result['ratification_event_uid'])
    assert issuer._events(hub.conn, next(iter(selected['tasks'])), cert.ACTIVATED) == []
    assert issuer._events(hub.conn, TARGET.owner_task, cert.AUDIT) == []
    monkeypatch.setattr(issuer, '_append', append)
    assert issuer.activate(hub.conn, result['ratification_event_uid'])['applied']


def test_no_board_writer_before_source_reservation(issuance):
    hub, selected, _, _ = issuance
    with kb.write_txn(hub.conn):
        with pytest.raises(Refused, match='historical_source_lock_order'):
            issuer.ratify(hub.conn, selected)


def test_missing_new_native_choice_is_typed_and_does_not_reuse_old_operation(issuance):
    hub, selected, path, _ = issuance
    with sqlite3.connect(path) as conn:
        conn.execute('DELETE FROM kanban_projections')
    with pytest.raises(Refused, match='amendment_exact_native_ratification_missing'):
        issuer.ratify(hub.conn, selected)
    assert issuer._events(hub.conn, TARGET.owner_task, cert.RATIFIED) == []


def test_actual_worker_actor_cannot_issue_even_with_native_evidence(issuance, monkeypatch):
    hub, selected, _, _ = issuance
    # Restore real authority resolution; no supplied synthetic actor can enter it.
    monkeypatch.setattr(issuer, '_authority', real_authority)
    from hermes_cli import kanban_scope_renewal_cli as roles
    from hermes_cli import kanban_comment_writer as writers
    from hermes_cli.kanban_scope_renewal import Actor
    monkeypatch.setattr(issuer, '_home', lambda conn: 'hub')
    monkeypatch.setattr(writers, 'cli_comment_writer', lambda: 'agent:fixture')
    monkeypatch.setattr(writers, 'ancestry_environs', lambda: [{}])
    monkeypatch.setattr(roles, 'resolve_actor', lambda *a, **kw: Actor('agent', 'worker-session', 'creator_task'))
    with pytest.raises(Refused, match='historical_owning_chat_required'):
        issuer.ratify(hub.conn, selected)


@pytest.mark.parametrize('kind,released,worker', [('created', 0, False), ('shepherd', 0, False),
                                                ('created', 1, False), ('created', 0, True)])
def test_real_actor_resolver_requires_unreleased_created_chat(issuance, monkeypatch, kind, released, worker):
    hub, selected, _, actor = issuance
    from hermes_cli import kanban_comment_writer as writers
    from hermes_cli import kanban_db_sync as sync
    with kb.write_txn(hub.conn):
        hub.conn.execute('DELETE FROM task_chat_links WHERE task_id=?', (TARGET.owner_task,))
        hub.conn.execute('INSERT INTO task_chat_links(uid,task_id,chat_gateway,chat_profile,chat_session,kind,released,created_at) '
                         'VALUES(?,?,?,?,?,?,?,1)', (sync.uuid7(), TARGET.owner_task, 'hub', 'default', actor['session'], kind, released))
    monkeypatch.setattr(issuer, '_authority', real_authority)
    monkeypatch.setattr(issuer, '_home', lambda conn: 'hub')
    monkeypatch.setattr(writers, 'cli_comment_writer', lambda: ('agent', actor['session'], '123:HERMES_AGENT'))
    env = dict(HERMES_SESSION_ID=actor['session'])
    if worker:
        env['HERMES_KANBAN_WORKER_TASK'] = TARGET.owner_task
    monkeypatch.setattr(writers, 'ancestry_environs', lambda: [env])
    if kind == 'created' and not released and not worker:
        assert issuer.ratify(hub.conn, selected)['applied']
    else:
        with pytest.raises(Refused, match='historical_owning_chat_required'):
            issuer.ratify(hub.conn, selected)
        assert issuer._events(hub.conn, TARGET.owner_task, cert.RATIFIED) == []
