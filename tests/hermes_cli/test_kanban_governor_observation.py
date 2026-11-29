"""Canonical read-only observations cannot be reused across work/owner ABA."""
from copy import deepcopy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_dispatch_owner as owners
from hermes_cli import kanban_governor_observation as obs
from hermes_cli import kanban_governor_revision as revisions


@pytest.fixture
def source(tmp_path, monkeypatch):
    path = tmp_path / 'kanban.db'
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('CREATE TABLE tasks(id TEXT PRIMARY KEY,status TEXT,assignee TEXT,sync_version INTEGER)')
    revisions.install(conn)
    monkeypatch.setattr(kb, 'board_own_db_path', lambda board: path)
    monkeypatch.setattr(kb, 'board_metadata_path', lambda board: tmp_path / 'board.json')
    monkeypatch.setattr(kb, '_assert_not_delegated_child_mutation', lambda: None)
    hub = SimpleNamespace(ident=SimpleNamespace(gateway='gateway-a'))
    yield conn, path, hub
    conn.close()


def sample(source):
    return obs.sample(source[1], board='default', hub=source[2], now=1000)


def consume(source, doc, *, now=1001):
    return obs.consume(source[1], doc, board='default', hub=source[2], now=now)


def test_canonical_empty_positive_never_fabricates_globals_or_ticks(source):
    conn, path, _ = source
    before = list(conn.iterdump())
    doc = sample(source)
    got = consume(source, doc)
    assert got['kind'] == 'no_open_work' and got['task_charges'] == 0
    assert got['globals_observed'] == [] and got['rule_observations'] == {}
    assert 'tick_at' not in got
    assert got['sampled_at'] == 1000 and got['expires_at'] == 1180
    assert list(conn.iterdump()) == before
    assert not path.with_suffix('.db.governors.json').exists()


@pytest.mark.parametrize('terminal', [False, True])
def test_new_work_after_publication_including_terminal_aba(source, terminal):
    conn, _, _ = source
    doc = sample(source)
    conn.execute("INSERT INTO tasks VALUES('new','ready','worker',NULL)")
    if terminal:
        conn.execute("UPDATE tasks SET status='done'")
        conn.execute('DELETE FROM tasks')
    with pytest.raises(ValueError, match='changed'):
        consume(source, doc)


def test_new_work_before_publication_and_actual_open_rule_observation(source):
    conn, _, _ = source
    conn.execute("INSERT INTO tasks VALUES('review','review','worker',NULL)")
    conn.execute("INSERT INTO tasks VALUES('todo','todo','worker',NULL)")
    doc = sample(source)
    assert doc['kind'] == 'observed_open_work' and doc['open_count'] == 2
    assert doc['task_charges'] is None
    assert doc['rule_observations'] == {'unassigned': {'review': {'verdict': 'pass'}}}
    assert consume(source, doc)['available']
    forged_empty = deepcopy(doc)
    forged_empty.update(kind='no_open_work', open_count=0, task_charges=0, rule_observations={})
    with pytest.raises(ValueError, match='changed'):
        consume(source, forged_empty)


def test_owner_aba_invalidates_even_same_task_census(source):
    _, path, _ = source
    owners.set_dispatch_owner(path, 'owner-a')
    doc = sample(source)
    owners.set_dispatch_owner(path, 'owner-b')
    owners.set_dispatch_owner(path, 'owner-a')
    with pytest.raises(ValueError, match='changed'):
        consume(source, doc)


@pytest.mark.parametrize('status', ['running', 'review', 'todo', 'ready', 'scheduled', 'blocked', 'triage'])
def test_all_nonterminal_statuses_are_open(source, status):
    source[0].execute('INSERT INTO tasks VALUES(?,?,?,NULL)', ('card', status, 'worker'))
    doc = sample(source)
    assert doc['open_count'] == 1 and doc['kind'] == 'observed_open_work'
    assert doc['task_charges'] is None


def test_unknown_status_invalidates_completeness(source):
    source[0].execute("INSERT INTO tasks VALUES('unknown','new-status','worker',NULL)")
    with pytest.raises(ValueError, match='unknown task status'):
        sample(source)


@pytest.mark.parametrize('change', [
    {'version': 2}, {'version': True}, {'producer': 'foreign'}, {'producer_version': 2},
    {'sampled_at': 1002}, {'expires_at': 9000}, {'expires_at': float('nan')},
    {'kind': 'other'}, {'task_charges': False}, {'globals_observed': ['host_slots']},
])
def test_malformed_foreign_incompatible_evidence(source, change):
    doc = sample(source)
    doc.update(change)
    with pytest.raises(ValueError):
        consume(source, doc)


@pytest.mark.parametrize('doc', [None, [], {}, {'version': 1}])
def test_missing_evidence(source, doc):
    with pytest.raises(ValueError):
        consume(source, doc)


def test_expiry_and_future_do_not_renew_on_consumption(source):
    doc = sample(source)
    with pytest.raises(ValueError, match='stale'):
        consume(source, doc, now=1181)
    with pytest.raises(ValueError, match='future'):
        consume(source, doc, now=999)
    assert consume(source, doc, now=1180)['expires_at'] == 1180


def test_foreign_gateway_and_board(source):
    doc = sample(source)
    doc['binding']['gateway'] = 'other'
    with pytest.raises(ValueError, match='changed'):
        consume(source, doc)
    doc = sample(source)
    doc['binding']['board'] = 'other'
    with pytest.raises(ValueError, match='changed'):
        consume(source, doc)


def test_db_replacement_and_archive(source):
    conn, path, _ = source
    doc = sample(source)
    replacement = path.with_suffix('.replacement')
    with sqlite3.connect(replacement) as other:
        conn.backup(other)
    conn.close()
    replacement.replace(path)
    with pytest.raises(ValueError, match='changed'):
        consume(source, doc)
    (path.parent / 'board.json').write_text(json.dumps({'archived': True}))
    with pytest.raises(ValueError, match='archived'):
        sample(source)
