"""Operator opt-in real ActionStore→issuer→claim composition on disposable stores.

The companion producer is optional in core CI. External original-request lookup
and OS chat ancestry are explicit fixture adapters, not live authority evidence.
"""
from contextlib import redirect_stdout
import importlib
import io
import json
import os
from pathlib import Path
import sqlite3

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_usage_accounting as accounting
from hermes_cli import kanban_usage_disposition as issuer
from hermes_cli import kanban_usage_disposition_source as source
from hermes_cli.kanban_selfwork_exception import TARGET
from tests.hermes_cli import test_kanban_usage_modern_issuance as modern

kanban_home = modern.kanban_home
svc = modern.svc
gws = modern.gws
prior = modern.prior
native = modern.native
issuance = modern.issuance
modern_selection = modern.modern_selection
modern_issuance = modern.modern_issuance


@pytest.mark.parametrize('review', [False, True])
@pytest.mark.parametrize('pickup', [False, True])
def test_real_native_producer_to_cli_authority_and_claim(modern_issuance, gws, tmp_path, monkeypatch, review, pickup, request):
    addfinalizer = request.addfinalizer
    companion = os.environ.get('HERMES_TEST_NATIVE_PRODUCER_SOURCE')
    if not companion:
        pytest.skip('operator integration requires explicit user-steps companion source')
    assert companion is not None
    companion = Path(companion)
    assert (companion / 'tests/test_kanban_mirror.py').is_file()
    monkeypatch.syspath_prepend(str(companion / 'tests'))
    producer = importlib.import_module('test_kanban_mirror')
    (hub, manifest, _, actor), prior = modern_issuance
    home = tmp_path / 'actual-native'
    (home / 'user-steps').mkdir(parents=True)
    mirror, store, board_path, request = producer.fixture(home / 'user-steps')
    owner = dict(gatewayId='install:fixture-install', profile='default', storedSessionId='session-a')
    request.update(scope=source.ask_scope(manifest), choices=source._CHOICES,
                   action='Ratify exact UNKNOWN selection. Unblock = policy only; archive = keep hold.')
    with sqlite3.connect(board_path) as conn:
        conn.execute('UPDATE tasks SET id=?,human_request=?', (TARGET.owner_task, json.dumps(request)))
        conn.execute('UPDATE task_events SET task_id=?', (TARGET.owner_task,))
    mirror.reconcile(owner)
    requests = store.requests(owner)
    assert len(requests) == 1
    request = requests[0]
    choice = request['choices'][0]
    decision = store.decide(owner, dict(requestId=request['requestId'], expectedRevision=request['revision'],
        choiceId=choice['id'], revisionText=choice['label'], idempotencyKey='exact-disposable-selection'))
    operation = decision['operation']
    delivery = store.dispatch(owner, operation['operationId'], mirror)
    assert delivery['operation']['dispatchState'] == 'delivered'
    assert store.dispatch(owner, operation['operationId'], mirror) == delivery
    from hermes_cli import kanban_card_answer_runtime as runtime
    from hermes_cli import kanban_comment_writer as writers
    from tests.hermes_cli import test_kanban_usage_disposition_issuer as authority
    monkeypatch.setattr(runtime, '_profile', lambda: ('default', home))
    monkeypatch.setattr(issuer, '_authority', authority.real_authority)
    monkeypatch.setattr(issuer, '_home', lambda conn: 'hub')
    monkeypatch.setattr(writers, 'cli_comment_writer', lambda: ('agent', actor['session'], '123:HERMES_AGENT'))
    monkeypatch.setattr(writers, 'ancestry_environs', lambda: [dict(HERMES_SESSION_ID=actor['session'])])
    with kb.write_txn(hub.conn):
        # The actual accounting coordinator is an independent held decision, not
        # another runnable candidate that can consume the one-row pickup budget.
        hub.conn.execute("UPDATE tasks SET status='blocked' WHERE id=?", (TARGET.owner_task,))
        hub.conn.execute('INSERT INTO task_chat_links(uid,task_id,chat_gateway,chat_profile,chat_session,kind,released,created_at) '
                         'VALUES(?,?,?,?,?,?,?,1)',
                         ('real-producer-owner-link', TARGET.owner_task, 'hub', 'default', actor['session'], 'created', 0))
    selected = tmp_path / 'selected.json'
    selected.write_text(json.dumps(manifest))
    # A native choice does not authorize the admitted worker to ratify itself.
    with monkeypatch.context() as worker_actor:
        worker_actor.setattr(writers, 'ancestry_environs', lambda: [dict(
            HERMES_SESSION_ID=actor['session'], HERMES_KANBAN_WORKER_TASK=TARGET.owner_task)])
        refused_output = io.StringIO()
        with redirect_stdout(refused_output):
            assert issuer.main(['ratify-modern-amendment', str(selected)]) == 1
        assert json.loads(refused_output.getvalue())['reason'] == 'historical_owning_chat_required'
    assert not issuer._events(hub.conn, TARGET.owner_task, 'usage_unknown_manifest_ratified')
    def command(args):
        output = io.StringIO()
        with redirect_stdout(output):
            status = issuer.main(args)
        result = json.loads(output.getvalue())
        assert status == 0, result
        return result
    ratified = command(['ratify-modern-amendment', str(selected)])
    repeated = command(['ratify-modern-amendment', str(selected)])
    assert repeated['ratification_event_uid'] == ratified['ratification_event_uid']
    assert repeated['applied'] is False
    active = command(['activate', ratified['ratification_event_uid']])
    assert active['applied']
    assert command(['activate', ratified['ratification_event_uid']])['applied'] is False
    task, rid = prior[3:5]
    claim = modern.floors.set_lane(prior, review)
    target, target_rid = hub, rid
    carrier_owner, carrier_rid = hub, rid
    if pickup:
        from hermes_cli import kanban_db_sync as sync
        from hermes_cli import kanban_worker_node as node
        from tests.hermes_cli import test_kanban_worker_node as gateways
        from tests.hermes_cli import test_kanban_spend_budget as spending
        entry = manifest['tasks'][task][0]
        # Explicit fixture setup: the historical carrier belongs to its original
        # source, not the hub. Do not send it on the hub's authenticated outbox.
        originals = hub.conn.execute('SELECT uid,kind,payload,created_at FROM task_events '
                                     'WHERE task_id=? AND run_id=? ORDER BY id', (task, rid)).fetchall()
        with kb.write_txn(hub.conn):
            for event in originals:
                hub.conn.execute("DELETE FROM kanban_sync_outbox WHERE table_name='task_events' AND row_uid=?",
                                 (event[0],))
        hub.round()
        origin = gateways.Gateway(tmp_path, entry['original_source_gateway'], hub.svc, monkeypatch, pickup=False)
        addfinalizer(origin.conn.close)
        origin.round()
        replica = node.open_replica(origin.conn)
        assert replica is not None
        try:
            assert node.import_cards(origin.conn, replica, [task]) == [task]
        finally:
            replica.close()
        carrier_rid = origin.conn.execute('SELECT id FROM task_runs WHERE uid=?', (entry['run_uid'],)).fetchone()[0]
        with kb.write_txn(origin.conn):
            for uid, kind, payload, created_at in originals:
                origin.conn.execute('INSERT INTO task_events(uid,task_id,run_id,kind,payload,created_at,origin_gateway) '
                                    'VALUES(?,?,?,?,?,?,?)', (uid, task, carrier_rid, kind,
                                    payload, created_at, entry['original_source_gateway']))
        origin.round()
        hub.round()
        carrier_owner = origin
        worker = gws[1]
        worker.round()
        worker.enter()
        unrelated = kb.create_task(worker.conn, title='producer pickup FK offset', assignee='default')
        spending._run(worker.conn, unrelated, usage={'cache_read_tokens': 0})
        report = node.pickup(worker.conn, budget=1)
        assert kb.get_task(worker.conn, task) is not None, report
        assert kb.get_task(worker.conn, TARGET.owner_task) is None
        target_rid = worker.conn.execute('SELECT id FROM task_runs WHERE uid=?',
            (manifest['tasks'][task][0]['run_uid'],)).fetchone()[0]
        assert target_rid != rid
        target = worker
    # UNKNOWN plus missing authentic lower-bound fields still refuses after a real
    # native choice. Neither action is a final receipt or additional budget.
    assert claim(target.conn, task) is None
    from hermes_cli import kanban_db_sync as sync
    assert sync.pop_claim_deferral(task) == 'historical_usage_floor_pending'
    assert accounting.pending(target.conn, task) == [target_rid]
    carrier_owner.enter()
    # Explicit original-source fixture, captured at INSERT by the real outbox;
    # this does not claim a transported native SDK receipt was produced.
    with kb.write_txn(carrier_owner.conn):
        carrier_owner.conn.execute('INSERT INTO task_events(task_id,run_id,kind,payload,created_at,origin_gateway) '
                         'VALUES(?,?,?,?,?,?)', (task, carrier_rid, 'worker_result',
                         json.dumps(dict(pid=os.getpid(), claim_lock=prior[5], exit_code=75,
                                         usage=dict(input_tokens=0, output_tokens=0, cache_read_tokens=123,
                                                    cache_write_tokens=0), usage_final=False, usage_no_turn=False)),
                         manifest['historical_cutoff']-5, manifest['tasks'][task][0]['original_source_gateway']))
    if pickup:
        carrier_owner.round()
        hub.round()
        target.round()
        target.enter()
    assert claim(target.conn, task) is not None, sync.pop_claim_deferral(task)
    assert accounting.pending(target.conn, task) == [target_rid]
    assert accounting.receipts(target.conn, task, [target_rid])[target_rid]['cache_read_tokens'] == 123
    assert store.dispatch(owner, operation['operationId'], mirror) == delivery
