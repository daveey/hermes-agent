"""Real SQLite reservation tests for the disposition source adapter, not activation proof.

All source and board rows are disposable. Runtime path/installation discovery is
substituted, never a caller-supplied source path or session. No native producer is
run and no live authority is inspected.
"""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from hermes_cli import install_identity
from hermes_cli import kanban_card_answer_runtime as runtime
from hermes_cli import kanban_selfwork_local_source as canonical


def adapter():
    from hermes_cli import kanban_usage_native_source
    return kanban_usage_native_source


@pytest.fixture(params=['wal', 'delete'])
def native(tmp_path, monkeypatch, request):
    monkeypatch.setattr(runtime, '_profile', lambda: ('default', tmp_path))
    monkeypatch.setattr(install_identity, 'get_install_id', lambda: 'fixture-install')
    owner = dict(gatewayId='install:fixture-install', profile='default', storedSessionId='chooser')
    choices = [dict(effect='answer', id='card-0', label='Allow scoped UNKNOWN'),
               dict(effect='answer', id='card-1', label='Keep hold')]
    frozen = dict(requestId='request', revision=1, owner=owner, kind='choice', choices=choices)
    snapshot = dict(task='decision-task', session='chooser', generation=1,
                    ask=dict(choices=[dict(label='Allow scoped UNKNOWN', value='allow_unknown'),
                                      dict(label='Keep hold', value='keep_hold')]))
    op = dict(operationId='operation', owner=owner, requestId='request', revision=1,
              recordedAt='2026-01-01T00:00:00Z', dispatchState='delivered', idempotencyKey='key',
              binding=dict(digest='binding', questionKey='question', scopeDigest='scope'),
              intent=dict(request=frozen, effect='answer', revisionText=choices[0]['label'],
                          executionAuthorized=False, permissionGrants=[]),
              decision=dict(requestId='request', expectedRevision=1, choiceId='card-0',
                            revisionText=choices[0]['label'], idempotencyKey='key'))
    fingerprint = canonical.digest([op['intent'], op['decision']])
    op['receipt'] = dict(destination='kanban_ask', board='default', task='decision-task',
                         operationId='operation', value='allow_unknown', executionStarted=False,
                         fingerprint=fingerprint)
    resolution = dict(choiceId='card-0', operationId='operation', revision=1, recordedAt=op['recordedAt'])
    path = tmp_path / 'user-steps/actions.sqlite3'
    path.parent.mkdir()
    ns = '["install:fixture-install","default"]'
    with sqlite3.connect(path) as c:
        c.execute('PRAGMA journal_mode=' + request.param)
        c.executescript('''
            CREATE TABLE operations(namespace TEXT, session TEXT, id TEXT, body TEXT);
            CREATE TABLE kanban_projections(namespace TEXT, session TEXT, request_id TEXT,
                board TEXT, task TEXT, request TEXT, snapshot TEXT);
            CREATE TABLE requests(namespace TEXT, session TEXT, id TEXT, revision INTEGER,
                state TEXT, resolution TEXT);
            CREATE TABLE revisions(namespace TEXT, id TEXT, revision INTEGER, body TEXT);
        ''')
        c.execute('INSERT INTO operations VALUES(?,?,?,?)', (ns, 'chooser', 'operation', json.dumps(op)))
        c.execute('INSERT INTO kanban_projections VALUES(?,?,?,?,?,?,?)',
                  (ns, 'chooser', 'request', 'default', 'decision-task', json.dumps(frozen), json.dumps(snapshot)))
        c.execute('INSERT INTO requests VALUES(?,?,?,?,?,?)',
                  (ns, 'chooser', 'request', 1, 'open', json.dumps(resolution)))
        c.execute('INSERT INTO revisions VALUES(?,?,?,?)', (ns, 'request', 1, json.dumps(frozen)))
    expected = dict(operation_id='operation', task='decision-task', choice_value='allow_unknown',
                    fingerprint=fingerprint, binding=op['binding'])
    return path, expected, op, snapshot


def rows(path):
    with sqlite3.connect(path) as c:
        return (c.execute('SELECT type,name,sql FROM sqlite_master ORDER BY name').fetchall(),
                [c.execute('SELECT * FROM ' + table).fetchall() for table in
                 ('operations', 'kanban_projections', 'requests', 'revisions')],
                c.execute('PRAGMA journal_mode').fetchone())


def test_source_reservation_spans_board_commit_and_never_mutates_native(native, tmp_path):
    path, expected, _, _ = native
    before = rows(path)
    source = adapter()
    with sqlite3.connect(path, timeout=0) as withdrawal, sqlite3.connect(tmp_path / 'board.sqlite3') as board:
        board.execute('CREATE TABLE grants(id TEXT)')
        with source.reservation(**expected) as evidence:
            assert evidence['source']['session'] == 'chooser'
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                withdrawal.execute("UPDATE requests SET state='withdrawn'")
            board.execute('BEGIN IMMEDIATE')
            board.execute("INSERT INTO grants VALUES('grant')")
            evidence.validate_identity()
            board.commit()
            # Still reserved after board COMMIT, before the authority context exits.
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                withdrawal.execute("UPDATE requests SET state='withdrawn'")
        assert rows(path) == before
        withdrawal.execute("UPDATE requests SET state='withdrawn'")
        withdrawal.commit()
        assert board.execute('SELECT * FROM grants').fetchall() == [('grant',)]
    with pytest.raises(source.Refused, match='^native_request_revision_changed$'):
        with source.reservation(**expected):
            pytest.fail('withdrawn authority accepted')


def test_withdrawal_first_writes_no_board_grant(native, tmp_path):
    path, expected, _, _ = native
    with sqlite3.connect(path) as c:
        c.execute("UPDATE requests SET state='withdrawn'")
    source = adapter()
    with sqlite3.connect(tmp_path / 'board.sqlite3') as board:
        board.execute('CREATE TABLE grants(id TEXT)')
        with pytest.raises(source.Refused, match='^native_request_revision_changed$'):
            with source.reservation(**expected):
                board.execute("INSERT INTO grants VALUES('wrong')")
        assert board.execute('SELECT * FROM grants').fetchall() == []


def test_busy_source_is_typed_and_never_falls_back_to_snapshot(native):
    path, expected, _, _ = native
    source = adapter()
    with sqlite3.connect(path) as contender:
        contender.execute('BEGIN IMMEDIATE')
        with pytest.raises(source.Refused, match='^native_authority_reservation_unavailable$'):
            with source.reservation(**expected):
                pytest.fail('busy source accepted')


def test_exception_releases_reservation(native):
    path, expected, _, _ = native
    source = adapter()
    with pytest.raises(RuntimeError, match='abort board transaction'):
        with source.reservation(**expected):
            raise RuntimeError('abort board transaction')
    with sqlite3.connect(path, timeout=0) as c:
        c.execute('BEGIN IMMEDIATE')


def test_missing_source_does_not_create_database(native):
    path, expected, _, _ = native
    path.unlink()
    source = adapter()
    with pytest.raises(source.Refused, match='^native_authority_reservation_unavailable$'):
        with source.reservation(**expected):
            pytest.fail('missing source accepted')
    assert not path.exists()


def test_reserved_connection_is_select_only(native):
    _, expected, _, _ = native
    source = adapter()
    with source.reservation(**expected) as evidence:
        for sql in ("UPDATE requests SET state='withdrawn'", 'CREATE TABLE unsafe(id INTEGER)'):
            with pytest.raises(sqlite3.OperationalError, match='readonly'):
                evidence._conn.execute(sql)
        evidence.validate_identity()


def test_source_replacement_is_rejected_before_board_commit(native):
    path, expected, _, _ = native
    source = adapter()
    with source.reservation(**expected) as evidence:
        path.rename(path.with_suffix('.reserved'))
        with sqlite3.connect(path) as replacement:
            replacement.execute('CREATE TABLE impostor(id INTEGER)')
        with pytest.raises(source.Refused, match='^native_source_identity_changed$'):
            evidence.validate_identity()


def test_board_busy_abort_releases_native_reservation(native, tmp_path):
    path, expected, _, _ = native
    source = adapter()
    board_path = tmp_path / 'busy-board.sqlite3'
    with sqlite3.connect(board_path, timeout=0) as busy, sqlite3.connect(board_path, timeout=0) as issuer:
        busy.execute('CREATE TABLE grants(id TEXT)')
        busy.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            with source.reservation(**expected):
                issuer.execute('BEGIN IMMEDIATE')
        with sqlite3.connect(path, timeout=0) as next_writer:
            next_writer.execute('BEGIN IMMEDIATE')
        assert issuer.execute('SELECT * FROM grants').fetchall() == []


@pytest.mark.parametrize('field,value,reason', [
    ('dispatchState', 'pending', 'native_operation_mismatch'),
    ('owner', {}, 'native_operation_mismatch'),
    ('operationId', 'other', 'native_operation_mismatch'),
    ('recordedAt', '', 'native_operation_mismatch'),
    ('provenance', {'type': 'remote'}, 'native_operation_mismatch'),
    ('binding', {}, 'native_operation_binding_mismatch'),
    ('receipt', {}, 'native_operation_receipt_mismatch'),
])
def test_invalid_source_operation_cannot_authorize(native, field, value, reason):
    path, expected, op, _ = native
    op[field] = value
    with sqlite3.connect(path) as c:
        c.execute('UPDATE operations SET body=?', (json.dumps(op),))
    source = adapter()
    with pytest.raises(source.Refused, match='^' + reason + '$'):
        with source.reservation(**expected):
            pytest.fail('invalid operation accepted')


@pytest.mark.parametrize('target,field,value,reason', [
    ('intent', 'executionAuthorized', True, 'native_operation_intent_mismatch'),
    ('intent', 'permissionGrants', ['execute'], 'native_operation_intent_mismatch'),
    ('intent', 'request', {}, 'native_operation_intent_mismatch'),
    ('intent', 'revisionText', 'Keep hold', 'native_choice_mismatch'),
    ('decision', 'choiceId', 'card-1', 'native_choice_mismatch'),
    ('decision', 'expectedRevision', 2, 'native_operation_intent_mismatch'),
    ('decision', 'expectedRevision', True, 'native_operation_intent_mismatch'),
    ('decision', 'requestId', 'other', 'native_operation_intent_mismatch'),
    ('decision', 'idempotencyKey', 'other', 'native_operation_intent_mismatch'),
])
def test_native_intent_guards_not_masked_by_fingerprint(native, target, field, value, reason):
    path, expected, op, _ = native
    op[target][field] = value
    fingerprint = canonical.digest([op['intent'], op['decision']])
    expected['fingerprint'] = fingerprint
    op['receipt']['fingerprint'] = fingerprint
    with sqlite3.connect(path) as c:
        c.execute('UPDATE operations SET body=?', (json.dumps(op),))
    source = adapter()
    with pytest.raises(source.Refused, match='^' + reason + '$'):
        with source.reservation(**expected):
            pytest.fail('invalid intent accepted')


@pytest.mark.parametrize('field,value,reason', [
    ('task', 'other', 'native_projection_target_mismatch'),
    ('session', 'other', 'native_projection_target_mismatch'),
    ('generation', True, 'native_projection_target_mismatch'),
    ('ask', [], 'native_projection_target_mismatch'),
    ('ask', {'choices': []}, 'native_choice_mapping_mismatch'),
    ('ask', {'choices': [dict(label='Allow scoped UNKNOWN', value='other'),
                         dict(label='Keep hold', value='keep_hold')]}, 'native_choice_mismatch'),
])
def test_native_projection_cannot_lend_authority_to_different_subject(native, field, value, reason):
    path, expected, _, snapshot = native
    snapshot[field] = value
    with sqlite3.connect(path) as c:
        c.execute('UPDATE kanban_projections SET snapshot=?', (json.dumps(snapshot),))
    source = adapter()
    with pytest.raises(source.Refused, match='^' + reason + '$'):
        with source.reservation(**expected):
            pytest.fail('invalid projection accepted')


@pytest.mark.parametrize('commit', [False, True])
def test_process_death_releases_source_without_inventing_board_atomicity(native, tmp_path, commit):
    path, expected, _, _ = native
    board_path = tmp_path / 'crash-board.sqlite3'
    with sqlite3.connect(board_path) as c:
        c.execute('CREATE TABLE grants(id TEXT)')
    child = '''
import json, os, sqlite3, sys
from pathlib import Path
from hermes_cli import kanban_card_answer_runtime as runtime, install_identity
from hermes_cli import kanban_usage_native_source as source
home, board, expected, commit = sys.argv[1:]
runtime._profile = lambda: ('default', Path(home))
install_identity.get_install_id = lambda: 'fixture-install'
with source.reservation(**json.loads(expected)) as proof:
    conn = sqlite3.connect(board)
    conn.execute('BEGIN IMMEDIATE')
    conn.execute("INSERT INTO grants VALUES('grant')")
    proof.validate_identity()
    if commit == 'yes':
        conn.commit()
    os._exit(91)
'''
    before = rows(path)
    result = subprocess.run([sys.executable, '-B', '-c', child, str(path.parent.parent),
                             str(board_path), json.dumps(expected), 'yes' if commit else 'no'],
                            capture_output=True, text=True, timeout=20, check=False,
                            cwd=Path(__file__).resolve().parents[2])
    assert result.returncode == 91, result.stderr
    assert rows(path) == before
    with sqlite3.connect(path, timeout=0) as native_writer:
        native_writer.execute('BEGIN IMMEDIATE')
    with sqlite3.connect(board_path) as board:
        assert board.execute('SELECT * FROM grants').fetchall() == ([('grant',)] if commit else [])
