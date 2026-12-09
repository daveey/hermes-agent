"""Real caller boundary for explicit, graph-only remote coordination."""
import copy
import sqlite3

import pytest

from tests.persistence.aurora.legacy._worker_executions import AuroraWorkerExecutions
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import worker_graph_helpers as helpers

owned_graph = helpers.owned_graph
CLAIM = dict(epoch=1, execution_id='root', session_id='sid', generation=2)
SECRET = 'owned-adoption-secret'


def adapter(remote, *, read_only=False):
    from tests.persistence.aurora.legacy._worker_graph_coordination import WorkerGraphCoordination
    return WorkerGraphCoordination(remote, read_only=read_only)


def test_register_then_verify_claim_reads_remote_assignment(owned_graph):
    state = owned_graph
    repo = AuroraWorkerExecutions(adapter(state.remote))
    registered = repo.register(**CLAIM, kind='kanban', adoption_secret=SECRET)
    assert state.replaces == 1
    assert repo.verify_claim(execution_id='root', session_id='sid', generation=2,
                             adoption_secret=SECRET) == registered
    assert state.reads == 2


def test_setup_may_not_mutate_even_a_supported_table(owned_graph):
    local = adapter(owned_graph.remote)
    with pytest.raises(PersistenceError):
        local.write(lambda conn: None, setup=lambda conn: conn.execute(
            "INSERT INTO state_meta VALUES('not-schema','value')"))
    assert owned_graph.replaces == 0


def test_readonly_refuses_before_remote_read_or_publication(owned_graph):
    local = adapter(owned_graph.remote, read_only=True)
    before = copy.deepcopy(owned_graph.snapshot)
    with pytest.raises(PersistenceError):
        AuroraWorkerExecutions(local).register(**CLAIM, kind='kanban', adoption_secret=SECRET)
    assert owned_graph.reads == owned_graph.replaces == 0
    assert owned_graph.snapshot == before


@pytest.fixture(autouse=True)
def memory_only(monkeypatch):
    original = sqlite3.connect

    def connect(database, *args, **kwargs):
        assert database == ':memory:', 'graph must never open a physical SQLite file'
        return original(database, *args, **kwargs)
    monkeypatch.setattr(sqlite3, 'connect', connect)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', connect)

@pytest.mark.parametrize('use_cursor', [False, True])
@pytest.mark.parametrize('sql', [
    "INSERT INTO coordination VALUES('other','k','v')",
    "INSERT INTO state_meta SELECT 'k', value FROM coordination WHERE namespace='other'",
    'SELECT * FROM sessions',
    'CREATE TABLE obligations(id TEXT)',
    'DROP TABLE worker_executions', 'BEGIN', 'COMMIT',
    'PRAGMA query_only=OFF',
])
def test_unported_and_transaction_sql_refuse(owned_graph, use_cursor, sql):
    local = adapter(owned_graph.remote)
    before = copy.deepcopy(owned_graph.snapshot)
    def run(conn):
        target = conn.cursor() if use_cursor else conn
        target.execute(sql).fetchall()
    with pytest.raises(PersistenceError):
        local.write(run)
    assert owned_graph.snapshot == before and owned_graph.replaces == 0


@pytest.mark.parametrize('use_cursor', [False, True])
@pytest.mark.parametrize('parameters', [[], iter(())])
def test_empty_executemany_refuses_without_receipt(owned_graph, use_cursor, parameters):
    local = adapter(owned_graph.remote)
    def run(conn):
        target = conn.cursor() if use_cursor else conn
        target.executemany("INSERT INTO coordination VALUES(?,?,?)", parameters)
    with pytest.raises(PersistenceError):
        local.write(run)
    assert owned_graph.replaces == 0


@pytest.mark.parametrize('sql', [
    'SELECT 1', 'CREATE TABLE IF NOT EXISTS sessions(id TEXT)',
    'CREATE TABLE state_meta(key TEXT, value TEXT)',
    "INSERT INTO state_meta VALUES('key','value')",
    'DELETE FROM state_meta',
])
def test_setup_accepts_only_noop_existing_table_ddl(owned_graph, sql):
    local = adapter(owned_graph.remote)
    with pytest.raises(PersistenceError):
        local.write(lambda conn: None, setup=lambda conn: conn.execute(sql))
    assert owned_graph.replaces == 0


@pytest.mark.parametrize('result', ['cursor','connection','nested','generator','opaque'])
def test_lazy_connection_results_never_escape_or_publish(owned_graph, result):
    local = adapter(owned_graph.remote)
    def run(conn):
        values = {'cursor': conn.execute('SELECT 1'), 'connection':conn,
                  'nested': {'value':[conn.cursor()]}, 'generator':iter([1]), 'opaque':object()}
        return values[result]
    with pytest.raises(PersistenceError):
        local.write(run)
    assert owned_graph.replaces == 0
    with pytest.raises(PersistenceError):
        local.read(run, default=None)
    assert owned_graph.replaces == 0


@pytest.mark.parametrize('read_only', [False, True])
def test_closed_handles_and_callback_close_publish_nothing(owned_graph, read_only):
    local = adapter(owned_graph.remote, read_only=read_only)
    local.close()
    local.close()
    with pytest.raises(PersistenceError):
        local.read(lambda conn: 1, default=None)
    with pytest.raises(PersistenceError):
        local.write(lambda conn: 1)
    assert owned_graph.reads == owned_graph.replaces == 0
    other = adapter(owned_graph.remote)
    def close(conn):
        conn.execute("INSERT INTO state_meta VALUES('key','value')")
        other.close()
    with pytest.raises(PersistenceError):
        other.write(close)
    assert owned_graph.replaces == 0


def test_detached_rows_dataclasses_and_nested_values(owned_graph):
    from dataclasses import dataclass
    @dataclass
    class Value:
        data: object
    local = adapter(owned_graph.remote)
    value = local.read(lambda conn: Value({'rows':conn.execute('SELECT 1').fetchall(), 'tuple':(1,None)}), default=None)
    assert value.data['rows'][0][0] == 1
    assert value.data['tuple'] == (1,None)
    # A missing unported domain is never the caller-supplied default.
    with pytest.raises(PersistenceError):
        local.read(lambda conn: conn.execute('SELECT * FROM hosted_rooms').fetchall(), default=[])


def test_no_physical_sqlite_creation_or_mtime_change(owned_graph, tmp_path):
    existing = tmp_path / 'aurora-coordination.db'
    existing.write_bytes(b'untouched sentinel, not a database')
    before = (existing.stat().st_mtime_ns, existing.read_bytes(), set(tmp_path.iterdir()))
    local = adapter(owned_graph.remote)
    repo = AuroraWorkerExecutions(local)
    repo.register(**CLAIM, kind='kanban', adoption_secret=SECRET)
    with pytest.raises(PersistenceError):
        local.write(lambda conn: conn.execute('SELECT * FROM sessions').fetchall())
    local.close()
    assert (existing.stat().st_mtime_ns, existing.read_bytes(), set(tmp_path.iterdir())) == before


def test_readonly_read_and_missing_claim_remain_read_only(owned_graph):
    local = adapter(owned_graph.remote, read_only=True)
    assert local.read(lambda conn: conn.execute('SELECT count(*) FROM worker_executions').fetchone()[0], default=-1) == 0
    from persistence.core.errors import AuthorityRefusal
    with pytest.raises(AuthorityRefusal) as error:
        AuroraWorkerExecutions(local).verify_claim(execution_id='absent', session_id='sid', generation=2,
                                                   adoption_secret=SECRET)
    assert error.value.reason == 'not_found'
    assert owned_graph.replaces == 0

@pytest.mark.parametrize('kind', ['dataclass','mapping_key','dataclass_type'])
def test_indirect_connection_results_are_rejected(owned_graph, kind):
    from dataclasses import dataclass
    @dataclass
    class Value:
        item: object = None
    local = adapter(owned_graph.remote)
    def run(conn):
        return {'dataclass':Value(conn), 'mapping_key':{conn:1}, 'dataclass_type':Value}[kind]
    with pytest.raises(PersistenceError):
        local.write(run)
    assert owned_graph.replaces == 0


def test_read_callback_close_never_returns_success(owned_graph):
    local = adapter(owned_graph.remote)
    def run(conn):
        local.close()
        return 1
    with pytest.raises(PersistenceError):
        local.read(run, default=None)
    assert owned_graph.reads == 1 and owned_graph.replaces == 0

def observed(call):
    try:
        return ('ok', call())
    except (PersistenceError, TypeError, AttributeError, RecursionError) as exc:
        return ('error', type(exc).__name__)


@pytest.mark.parametrize('kind', ['scalar','row','dataclass','mapping','tuple','list'])
@pytest.mark.parametrize('write', [False, True])
def test_supported_result_shapes_are_accepted(owned_graph, kind, write):
    from dataclasses import dataclass
    from tests.persistence.aurora.legacy._worker_executions import ensure_worker_tables
    @dataclass
    class Value:
        item: object
    local = adapter(owned_graph.remote)
    def run(conn):
        row = conn.execute('SELECT 1').fetchone()
        return {'scalar':1, 'row':row, 'dataclass':Value(1), 'mapping':{'k':[1]},
                'tuple':(1,None), 'list':[1]}[kind]
    call = (lambda: local.write(run, setup=ensure_worker_tables)) if write else (lambda: local.read(run, default=None))
    outcome = observed(call)
    assert outcome[0] == 'ok', outcome
    result = outcome[1]
    if kind == 'row':
        assert result[0] == 1
    else:
        assert result == {'scalar':1, 'dataclass':Value(1), 'mapping':{'k':[1]}, 'tuple':(1,None), 'list':[1]}[kind]


def test_public_verified_assignment_is_accepted(owned_graph):
    local = adapter(owned_graph.remote)
    repo = AuroraWorkerExecutions(local)
    registration = observed(lambda: repo.register(**CLAIM, kind='kanban', adoption_secret=SECRET))
    assert registration[0] == 'ok', registration
    verified = observed(lambda: repo.verify_claim(execution_id='root', session_id='sid', generation=2, adoption_secret=SECRET))
    assert verified == registration