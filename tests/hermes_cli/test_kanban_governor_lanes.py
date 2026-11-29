"""Consumer qualification exercises real preparation and lanes read scopes."""
from contextlib import contextmanager
from copy import deepcopy
import sqlite3

import pytest

from tests.hermes_cli import test_kanban_governor_observation as helpers
from hermes_cli import kanban_governor_lanes as lanes
from hermes_cli import kanban_governor_observation as obs
from hermes_cli import kanban_dispatch_owner as owners
from hermes_cli.kanban_lanes_sources import read_view

source = helpers.source


@contextmanager
def view(path):
    with obs.open_reader(path) as conn:
        conn.row_factory = sqlite3.Row
        with read_view(conn, local=True, native_reader=True) as evidence:
            yield conn, evidence


@pytest.mark.parametrize('clock', [999, 1001, 1180, 1181])
def test_prepared_current_age_and_fixed_expiry(source, monkeypatch, clock):
    _, path, hub = source
    prepared = lanes.prepare(path, board='default', hub=hub, now=1000)
    monkeypatch.setattr(obs.time, 'time', lambda: clock)
    with view(path) as (conn, evidence):
        if not 1000 <= clock <= 1180:
            with pytest.raises(ValueError, match='stale|future|expired'):
                lanes.in_view(conn, evidence, prepared, board='default')
        else:
            result = lanes.in_view(conn, evidence, prepared, board='default')
            assert result['available'] and result['age_s'] == clock - 1000
            assert result['observation']['sampled_at'] == 1000
            assert result['observation']['expires_at'] == 1180
            assert result['idle_total'] == result['task_charges'] == 0
            assert result['globals'] == [] and result['cards'] == {}
            assert all(row['cards'] is None and row['unknown'] for row in result['governors'])


@pytest.mark.parametrize('mutation', ['owner', 'owner_aba', 'work_aba'])
def test_consumer_rejects_changed_source_after_prepare(source, monkeypatch, mutation):
    db, path, hub = source
    prepared = lanes.prepare(path, board='default', hub=hub, now=1000)
    monkeypatch.setattr(obs.time, 'time', lambda: 1001)
    if mutation.startswith('owner'):
        owners.set_dispatch_owner(path, 'different-owner')
        if mutation == 'owner_aba':
            owners.set_dispatch_owner(path, None)
    else:
        db.execute("INSERT INTO tasks VALUES('new','ready','worker',NULL)")
        db.execute('DELETE FROM tasks')
    with view(path) as (conn, evidence):
        with pytest.raises(ValueError, match='no longer matches'):
            lanes.in_view(conn, evidence, prepared, board='default')


def test_unqualified_input_and_unavailable_fence(source, monkeypatch):
    _, path, hub = source
    prepared = lanes.prepare(path, board='default', hub=hub, now=1000)
    monkeypatch.setattr(obs.time, 'time', lambda: 1001)
    with view(path) as (conn, evidence):
        with pytest.raises(ValueError, match='no qualified'):
            lanes.in_view(conn, evidence, {}, board='default')
        from hermes_cli import kanban_db_connect as kbc
        @contextmanager
        def unavailable(*args, **kwargs):
            yield False
        monkeypatch.setattr(kbc, '_dispatch_tick_lock', unavailable)
        with pytest.raises(ValueError, match='fence unavailable'):
            lanes.in_view(conn, evidence, prepared, board='default')


@pytest.mark.parametrize('field', ['selected_source', 'task_cut', 'open_count', 'rule_observations'])
def test_consumer_defends_each_selected_cut_field(source, monkeypatch, field):
    db, path, hub = source
    db.execute("INSERT INTO tasks VALUES('open','review','worker',NULL)")
    prepared = lanes.prepare(path, board='default', hub=hub, now=1000)
    monkeypatch.setattr(obs.time, 'time', lambda: 1001)
    # Corrupt one cached qualification field at a time after genuine preparation.
    qualified = deepcopy(prepared.qualified)
    if field == 'selected_source':
        qualified['binding'][field] = {}
    elif field == 'task_cut':
        qualified[field] = []
    elif field == 'open_count':
        qualified[field] = 0
    else:
        qualified[field] = {}
    corrupt = lanes.Prepared(prepared.document, qualified)
    with view(path) as (conn, evidence):
        with pytest.raises(ValueError):
            lanes.in_view(conn, evidence, corrupt, board='default')


def test_observed_open_work_never_claims_empty_or_global_pass(source, monkeypatch):
    db, path, hub = source
    db.execute("INSERT INTO tasks VALUES('open','review','worker',NULL)")
    prepared = lanes.prepare(path, board='default', hub=hub, now=1000)
    monkeypatch.setattr(obs.time, 'time', lambda: 1001)
    with view(path) as (conn, evidence):
        result = lanes.in_view(conn, evidence, prepared, board='default')
    assert result['idle_total'] is None and result['task_charges'] is None
    assert result['globals'] == [] and result['cards'] == {}
    assert result['observation']['rule_observations'] == {'unassigned': {'open': {'verdict': 'pass'}}}


@pytest.mark.parametrize('field,value', [
    ('board', 'foreign'), ('path', '/foreign/kanban.db'), ('inode', [-1, -1]),
])
def test_consumer_rejects_each_native_binding_field(source, monkeypatch, field, value):
    _, path, hub = source
    prepared = lanes.prepare(path, board='default', hub=hub, now=1000)
    monkeypatch.setattr(obs.time, 'time', lambda: 1001)
    qualified = deepcopy(prepared.qualified)
    qualified['binding'][field] = value
    corrupt = lanes.Prepared(prepared.document, qualified)
    with view(path) as (conn, evidence):
        with pytest.raises(ValueError, match='no longer matches'):
            lanes.in_view(conn, evidence, corrupt, board='default')


def test_consumer_cannot_extend_fixed_prepared_lifetime(source, monkeypatch):
    _, path, hub = source
    prepared = lanes.prepare(path, board='default', hub=hub, now=1000)
    qualified = deepcopy(prepared.qualified)
    qualified['expires_at'] = 9000
    monkeypatch.setattr(obs.time, 'time', lambda: 1181)
    corrupt = lanes.Prepared(prepared.document, qualified)
    with view(path) as (conn, evidence):
        with pytest.raises(ValueError, match='stale|malformed'):
            lanes.in_view(conn, evidence, corrupt, board='default')


@pytest.mark.parametrize('status', ['done', 'archived'])
def test_terminal_rows_are_exhaustive_empty_task_work(source, monkeypatch, status):
    db, path, hub = source
    db.execute('INSERT INTO tasks VALUES(?,?,?,NULL)', ('closed', status, 'worker'))
    prepared = lanes.prepare(path, board='default', hub=hub, now=1000)
    monkeypatch.setattr(obs.time, 'time', lambda: 1001)
    with view(path) as (conn, evidence):
        result = lanes.in_view(conn, evidence, prepared, board='default')
    assert result['available'] is True and result['kind'] == 'no_open_work'
    assert result['idle_total'] == result['task_charges'] == 0
    assert result['observation']['task_count'] == 1
    assert result['observation']['open_count'] == 0
