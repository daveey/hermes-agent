"""Modern singleton issuance/native reservation and ordinary claims. [daveey]

Uses explicit disposable native tables, not ActionStore producer or live authority.
"""
from contextlib import nullcontext
import json
import os
import sqlite3

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as connections
from hermes_cli import kanban_usage_accounting as accounting
from hermes_cli import kanban_usage_disposition as issuer
from tests.hermes_cli import test_kanban_usage_disposition_claim as claims
from tests.hermes_cli import test_kanban_usage_disposition_issuer as issuance_tests
from tests.hermes_cli import test_kanban_usage_floor_budget as floors
from tests.hermes_cli.test_kanban_usage_modern_commands import selected

kanban_home = claims.kanban_home
svc = claims.svc
gws = claims.gws
prior = claims.prior
native = issuance_tests.native
issuance = issuance_tests.issuance


@pytest.fixture
def modern_selection(monkeypatch):
    monkeypatch.setattr(claims, 'selected_pair', selected)


@pytest.fixture
def modern_issuance(modern_selection, issuance, monkeypatch):
    value = issuance
    hub, manifest, _, _ = value
    task = next(iter(manifest['tasks']))
    entry = manifest['tasks'][task][0]
    rid = hub.conn.execute('SELECT id FROM task_runs WHERE uid=?', (entry['run_uid'],)).fetchone()[0]
    lock = 'fixture-prior-claim'
    with kb.write_txn(hub.conn):
        # Explicit original-source fixture carrier. Not a real transport receipt.
        hub.conn.execute('UPDATE task_events SET origin_gateway=? WHERE task_id=?',
                         (entry['original_source_gateway'], task))
        # Seed original source identity at INSERT, so the real outbox captures
        # exactly the same immutable UID/origin later required on a worker.
        hub.conn.execute('INSERT INTO task_events(uid,task_id,run_id,kind,payload,created_at,origin_gateway) '
                         'VALUES(?,?,?,?,?,?,?)',
                         (entry['source_result_event_uid'], task, rid, 'worker_result',
                          json.dumps(dict(pid=os.getpid(), claim_lock=lock, exit_code=75,
                                          usage={}, usage_final=False, usage_no_turn=False)),
                          manifest['historical_cutoff']-10, entry['original_source_gateway']))
    monkeypatch.setattr(connections, 'connect_closing', lambda: nullcontext(hub.conn))
    monkeypatch.setattr(issuer, '_original', lambda: None)
    return value, (hub, None, manifest, task, rid, lock)


@pytest.mark.parametrize('review', [False, True])
def test_modern_cli_ratify_activate_preserves_missing_zero_and_late_partial(modern_issuance, tmp_path, monkeypatch, capsys, review):
    (hub, manifest, _, _), prior = modern_issuance
    _, _, _, task, rid, lock = prior
    path = tmp_path / 'selected.json'
    path.write_text(json.dumps(manifest))
    assert issuer.main(['ratify-modern-amendment', str(path)]) == 0
    ratified = json.loads(capsys.readouterr().out)
    assert issuer.main(['activate', ratified['ratification_event_uid']]) == 0
    active = json.loads(capsys.readouterr().out)
    assert active['applied']
    claim = floors.set_lane(prior, review)
    floors.refused(prior, claim, 'historical_usage_floor_pending')
    # Delivery of authentic zero fields remains nonfinal. Repeated/older source
    # observations cannot reduce the larger partial; same source custody retained.
    for usage in (dict.fromkeys(('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens'), 0),
                  {'cache_read_tokens': 123}, {'cache_read_tokens': 123}, {'cache_read_tokens': 0}):
        with kb.write_txn(hub.conn):
            kb._append_event(hub.conn, task, 'worker_result', dict(pid=os.getpid(), claim_lock=lock,
                exit_code=75, usage=usage, usage_final=False, usage_no_turn=False), run_id=rid)
            eid = hub.conn.execute("SELECT max(id) FROM task_events WHERE task_id=? AND kind='worker_result'", (task,)).fetchone()[0]
            hub.conn.execute('UPDATE task_events SET origin_gateway=? WHERE id=?',
                             (manifest['tasks'][task][0]['original_source_gateway'], eid))
    assert accounting.receipts(hub.conn, task, [rid])[rid]['cache_read_tokens'] == 123
    assert claim(hub.conn, task) is not None
    assert accounting.pending(hub.conn, task) == [rid]
    assert len(list(hub.conn.execute("SELECT id FROM task_events WHERE task_id=? AND kind='usage_unknown_disposition_activated'", (task,)))) == 1


def test_modern_missing_native_uses_specific_recoverable_refusal(modern_issuance, tmp_path, capsys):
    (hub, manifest, native_path, _), _ = modern_issuance
    with sqlite3.connect(native_path) as conn:
        conn.execute('DELETE FROM kanban_projections')
    path = tmp_path / 'selected.json'
    path.write_text(json.dumps(manifest))
    assert issuer.main(['ratify-modern-amendment', str(path)]) == 1
    assert json.loads(capsys.readouterr().out)['reason'] == 'modern_amendment_exact_native_ratification_missing'
    assert hub.conn.execute("SELECT count(*) FROM task_events WHERE kind='usage_unknown_manifest_ratified'").fetchone()[0] == 0
