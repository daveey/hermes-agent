"""Package deltas commit once without retaining an HTTP transaction."""
from datetime import datetime, UTC

import pytest

from hermes_cli.observability import shared_metrics as metrics
from persistence.core.errors import StoreUnavailable
from tests.hermes_cli import test_shared_metrics_rollup_batch as helpers

wired = helpers.wired
RESOURCE = helpers.RESOURCE

NOW = datetime(2026, 12, 12, tzinfo=UTC)


def seed(open_db, amount=3):
    with open_db() as conn:
        conn.execute("INSERT INTO telemetry_state VALUES ('install_id', 'fixed')")
        conn.execute(*metrics.SharedMetricsStore._counter_statement(
            'hermes.client.active', {}, RESOURCE, '2026-12-11', amount))


def test_package_stateless_and_delta(wired):
    store, calls, _, db = wired
    seed(db)
    first = store._create_package()
    assert first['metrics'][0]['value'] == 3
    assert first['install_id'] == 'fixed'
    assert store._create_package() is None
    assert sum(not p['read_only'] for p in calls) == 1
    with db() as conn:
        conn.execute(*store._counter_statement('hermes.client.active', {}, RESOURCE, '2026-12-11', 2))
    assert store._create_package()['metrics'][0]['value'] == 2
    assert store.counter_snapshot()[0]['packaged_value'] == 5


def test_competing_increment_replans_entire_delta(wired):
    store, _, hook, db = wired
    seed(db)
    def winner():
        hook['before'] = None
        with db() as conn:
            conn.execute(*store._counter_statement('hermes.client.active', {}, RESOURCE, '2026-12-11', 2))
    hook['before'] = winner
    assert store._create_package()['metrics'][0]['value'] == 5
    assert store.counter_snapshot()[0]['packaged_value'] == 5
    with db() as conn:
        assert conn.execute('SELECT count(*) FROM package_outbox').fetchone()[0] == 1


def test_competing_package_wins_without_duplicate(wired):
    store, _, hook, db = wired
    seed(db)
    def winner():
        hook['before'] = None
        assert store._create_package() is not None
    hook['before'] = winner
    assert store._create_package() is None
    with db() as conn:
        assert conn.execute('SELECT count(*) FROM package_outbox').fetchone()[0] == 1


def test_lost_reply_is_not_replayed(wired):
    store, calls, hook, db = wired
    seed(db)
    hook['lost'] = True
    with pytest.raises(StoreUnavailable, match='unknown outcome'):
        store._create_package()
    assert [p['read_only'] for p in calls] == [True, False]
    with db() as conn:
        assert conn.execute('SELECT count(*) FROM package_outbox').fetchone()[0] == 1
        assert conn.execute("SELECT stamp FROM consent_marks WHERE name='data'").fetchone()[0] == '2026-12-12T00:00:00Z'


def test_atomic_failure_rolls_back_outbox_mark_and_counters(wired):
    import sqlite3
    store, _, _, db = wired
    seed(db)
    with db() as conn:
        conn.execute("CREATE TRIGGER fail_package BEFORE UPDATE ON counter_aggregates "
                     "BEGIN SELECT RAISE(ABORT, 'package failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='package failure'):
        store._create_package()
    with db() as conn:
        assert conn.execute('SELECT count(*) FROM package_outbox').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM consent_marks').fetchone()[0] == 0
        assert conn.execute('SELECT packaged_value FROM counter_aggregates').fetchone()[0] == 0


def test_bounded_package_contention(wired):
    store, calls, hook, db = wired
    seed(db)
    def winner():
        with db() as conn:
            conn.execute(*store._counter_statement('hermes.client.active', {}, RESOURCE, '2026-12-11'))
    hook['before'] = winner
    with pytest.raises(StoreUnavailable, match='package contention'):
        store._create_package()
    assert len(calls) == 16
    with db() as conn:
        assert conn.execute('SELECT count(*) FROM package_outbox').fetchone()[0] == 0


def test_original_package_and_daily_gate_parity(wired, tmp_path, monkeypatch):
    from tests._fixtures.shared_metrics_store import SharedMetricsStore
    from tests._fixtures.metrics_package_original import OriginalPackages
    class Oracle(OriginalPackages, SharedMetricsStore):
        pass
    store, _, _, db = wired
    oracle = Oracle(tmp_path / 'oracle.sqlite3', tmp_path / 'outbox')
    seed(db)
    seed(oracle._connection)
    monkeypatch.setattr(metrics, '_utc_now', lambda: NOW)
    monkeypatch.setattr('tests._fixtures.metrics_package_original._utc_now', lambda: NOW)
    monkeypatch.setattr(metrics.uuid, 'uuid4', lambda: 'package-id')
    store._create_pending_packages_if_due()
    oracle._create_pending_packages_if_due()
    with db() as a, oracle._connection() as b:
        assert [tuple(r) for r in a.execute('SELECT * FROM package_outbox')] == [tuple(r) for r in b.execute('SELECT * FROM package_outbox')]
        assert [tuple(r) for r in a.execute('SELECT * FROM consent_marks')] == [tuple(r) for r in b.execute('SELECT * FROM consent_marks')]
    assert store.counter_snapshot() == oracle.counter_snapshot()
    with db() as conn:
        conn.execute(*store._counter_statement('hermes.client.active', {}, RESOURCE, '2026-12-11'))
    store._create_pending_packages_if_due()
    assert store.counter_snapshot()[0]['packaged_value'] == 3

def test_new_pending_group_invalidates_observation(wired):
    store, _, hook, db = wired
    seed(db)
    def winner():
        hook['before'] = None
        with db() as conn:
            conn.execute(*store._counter_statement('hermes.client.active', {}, RESOURCE, '2026-12-10', 7))
    hook['before'] = winner
    assert store._create_package()['metrics'][0]['value'] == 7
    assert store._create_package()['metrics'][0]['value'] == 3


def test_identity_race_uses_winning_identity(wired):
    store, _, hook, db = wired
    seed(db)
    with db() as conn:
        conn.execute("DELETE FROM telemetry_state WHERE key='install_id'")
    def winner():
        hook['before'] = None
        with db() as conn:
            conn.execute("INSERT INTO telemetry_state VALUES ('install_id','winner')")
    hook['before'] = winner
    assert store._create_package()['install_id'] == 'winner'


def test_empty_identity_is_created_atomically(wired):
    store, _, _, db = wired
    seed(db)
    with db() as conn:
        conn.execute("DELETE FROM telemetry_state WHERE key='install_id'")
    package = store._create_package()
    with db() as conn:
        assert conn.execute("SELECT value FROM telemetry_state WHERE key='install_id'").fetchone()[0] == package['install_id']
        assert conn.execute("SELECT count(*) FROM telemetry_state WHERE key='_package_plan'").fetchone()[0] == 0


def test_daily_plan_commits_all_periods_together(wired, monkeypatch):
    store, calls, _, db = wired
    seed(db)
    with db() as conn:
        conn.execute(*store._counter_statement('hermes.client.active', {}, RESOURCE, '2026-12-10', 7))
    monkeypatch.setattr(metrics, '_utc_now', lambda: NOW)
    store._create_pending_packages_if_due()
    assert sum(not p['read_only'] for p in calls) == 1
    with db() as conn:
        assert conn.execute('SELECT count(*) FROM package_outbox').fetchone()[0] == 2
    assert [r['packaged_value'] for r in store.counter_snapshot()] == [7, 3]


def test_daily_competitor_invalidates_entire_batch(wired, monkeypatch):
    store, _, hook, db = wired
    seed(db)
    monkeypatch.setattr(metrics, '_utc_now', lambda: NOW)
    def winner():
        hook['before'] = None
        store._create_pending_packages_if_due()
    hook['before'] = winner
    store._create_pending_packages_if_due()
    with db() as conn:
        assert conn.execute('SELECT count(*) FROM package_outbox').fetchone()[0] == 1


def test_invalid_dimensions_do_not_publish_partial_daily_plan(wired):
    store, _, _, db = wired
    seed(db)
    with db() as conn:
        conn.execute(*store._counter_statement('hermes.client.active', {'private': 'invalid'}, RESOURCE, '2026-12-12'))
    with pytest.raises(ValueError, match='Unsupported dimensions'):
        store._create_pending_packages_if_due()
    with db() as conn:
        assert conn.execute('SELECT count(*) FROM package_outbox').fetchone()[0] == 0
    assert all(r['packaged_value'] == 0 for r in store.counter_snapshot())
