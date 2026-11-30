"""Gateway-owned SQLite prefix worker, not a second sync loop.

Only a bounded apply transaction crosses this boundary. Transport, certification,
claim readiness, push scheduling and all postcommit observers stay in the gateway.
Spawn (never fork) prevents inheriting SQLite handles, locks or plugin threads.
The owner retains its PM generation and sync lease until this scope joins children.
"""
from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import multiprocessing
import socket
import sqlite3
from pathlib import Path

_WORKERS: contextvars.ContextVar[dict | None] = contextvars.ContextVar('sync_apply_workers', default=None)
REQUEST_TIMEOUT_S = 180.0


def _temp_schema(conn):
    return {row[0]: list(row[1:]) for row in conn.execute('SELECT name,type,tbl_name,sql FROM sqlite_temp_master')}


def _result_wire(result):
    wire = dataclasses.asdict(result)
    wire['changed_fields'] = {key: sorted(value) for key, value in result.changed_fields.items()}
    for key in ('decision_asks', 'reopened'):
        wire[key] = sorted(wire[key])
    return wire


def _result_read(wire):
    from hermes_cli.kanban_db_sync import ApplyResult
    wire['hooks'] = [tuple(hook) for hook in wire['hooks']]
    wire['left_terminal'] = [tuple(item) for item in wire['left_terminal']]
    wire['changed_fields'] = {key: set(value) for key, value in wire['changed_fields'].items()}
    for key in ('decision_asks', 'reopened'):
        wire[key] = set(wire[key])
    return ApplyResult(**wire)


def _error_read(wire):
    from hermes_cli.kanban_sync_apply_budget import ApplyBudgetExceeded
    from hermes_cli.kanban_containment_lifecycle import ContainmentRefused, ContainmentConflict
    from hermes_cli.kanban_replay_admission import RestoreRequired
    from hermes_cli.kanban_sync_quarantine import QuarantineSchemaRefused
    if wire[0] == 'ContainmentConflict':
        return ContainmentConflict(wire[1], **wire[2])
    types = {kind.__name__: kind for kind in (ValueError, RuntimeError, sqlite3.IntegrityError,
             sqlite3.OperationalError, ApplyBudgetExceeded, ApplyWorkerLost, ContainmentRefused,
             RestoreRequired, QuarantineSchemaRefused)}
    return types.get(wire[0], ApplyWorkerLost)(wire[1])


class ApplyWorkerLost(sqlite3.OperationalError):
    """No trustworthy apply acknowledgement; never retry in-process implicitly."""


@contextlib.contextmanager
def isolated_apply():
    """One gateway sync tenure owns and joins its lazily opened prefix workers."""
    workers = {}
    token = _WORKERS.set(workers)
    try:
        yield
    finally:
        _WORKERS.reset(token)
        for worker in workers.values():
            worker.close()


def current_worker(conn):
    workers = _WORKERS.get()
    if workers is None:
        return None
    if conn.in_transaction:
        raise ValueError('isolated apply requires its own transaction')
    if conn not in workers:
        workers[conn] = ApplyWorker(conn)
    return workers[conn]


@contextlib.contextmanager
def page_worker(conn):
    """Do not retain a child handle past the page that borrowed the parent DB.

    In particular, an idle child must not prevent a later board archive or
    generation replacement after the parent connection pool releases its handle.
    """
    workers = _WORKERS.get()
    if workers is None:
        yield
        return
    current_worker(conn)  # boot before measuring any bounded writer reservation
    try:
        yield
    finally:
        workers.pop(conn).close()


def apply_prefix(conn, changes, *, new_cursor, **kwargs):
    """The unchanged direct path remains for repair/CLI callers outside a tenure."""
    from hermes_cli import kanban_db_sync as sync
    worker = current_worker(conn)
    if worker is None:
        return sync.apply_remote_changes(conn, changes, new_cursor=new_cursor, **kwargs)
    if kwargs.get('keep') is not None or kwargs.get('allow_nested'):
        raise ValueError('isolated feed apply cannot transfer callbacks or nested custody')
    if _temp_schema(conn) != worker.temp_schema:
        raise ApplyWorkerLost('parent temporary schema changed during isolated page')
    observers = kwargs.pop('observers', True)
    from hermes_cli import kanban_sync_own_writes as credits
    credit = credits.before_isolated_apply(conn)
    result, steps, wake = worker.apply(changes, new_cursor, kwargs, credit=credit, observers=observers)
    if credit:
        credits.adopt_isolated_steps(conn, steps)
    if wake:
        sync.wake_dispatcher()
    from hermes_cli.kanban_sync_apply_receipts import recover
    recover(conn)
    return result


class ApplyWorker:
    def __init__(self, conn):
        from hermes_cli import kanban_db_sync as sync
        from hermes_constants import get_hermes_home
        from hermes_cli.kanban_dispatch_owner import connection_db_path
        from hermes_cli.kanban_sync_apply_channel import Channel
        from hermes_cli.kanban_sync_stop import checkpoint
        databases = list(conn.execute('PRAGMA database_list'))
        if any(row[1] not in {'main', 'temp'} for row in databases) or not databases[0][2]:
            raise ValueError('isolated apply requires only the native main database')
        # A connection reopened on an initialized file has no TEMP recorders.
        # Receipt recovery uses write_txn after the first prefix; install its
        # native recorders now so that acknowledgement cannot change the frozen
        # schema before prefix two. Keep unknown TEMP guards fail-closed.
        from hermes_cli.kanban_db_connect import write_txn
        with write_txn(conn):
            pass
        self.temp_schema = _temp_schema(conn)
        self.path = connection_db_path(conn, validate=False)
        stat = self.path.stat()
        self.identity = stat.st_dev, stat.st_ino
        state = sync.sync_state(conn)
        if state is None:
            raise ValueError('isolated apply requires enrolled sync identity')
        self.board_identity = state['board_id'], state['gateway_id']
        self.home = str(get_hermes_home())
        context = multiprocessing.get_context('spawn')
        parent, child = socket.socketpair()
        self.pipe = Channel(parent, timeout=REQUEST_TIMEOUT_S, checkpoint=checkpoint)
        self.process = context.Process(target=_serve, args=(child, self.path, self.identity, self.board_identity, self.home, self.temp_schema), daemon=True)
        try:
            self.process.start()
            child.close()
            message, self.child_home = self._receive()
            if message != 'ready' or self.child_home != self.home:
                raise ApplyWorkerLost('prefix worker did not bind its owning profile')
        except BaseException:
            child.close()
            self.close()
            raise

    def _receive(self):
        try:
            return self.pipe.recv()
        except (EOFError, OSError, ValueError) as exc:
            raise ApplyWorkerLost('prefix worker acknowledgement unavailable') from exc

    def apply(self, changes, cursor, kwargs, *, credit, observers):
        from hermes_cli.kanban_sync_apply_budget import _LIMIT
        try:
            self.pipe.send(([dataclasses.asdict(change) for change in changes], cursor, kwargs, _LIMIT.get(), credit, observers))
            kind, result = self._receive()
        except (EOFError, OSError) as exc:
            raise ApplyWorkerLost('prefix worker request unavailable') from exc
        if kind == 'error':
            raise _error_read(result)
        if kind != 'applied':
            raise ApplyWorkerLost('invalid prefix acknowledgement')
        result[0] = _result_read(result[0])
        result[1] = [tuple(step) for step in result[1]]
        return result

    def close(self):
        if self.process.pid is not None:
            self.pipe.close()  # EOF never blocks behind a stuck child reader
            self.process.join(2)
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(2)
            if self.process.is_alive():
                self.process.kill()
                self.process.join()
        self.pipe.close()


def _serve(pipe, path, identity, board_identity, home, temp_schema):
    # No secret hydration, plugins, networking, claims or sync-loop state here.
    from agent.runtime_scope import bind_state, scope_for_profile
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_sync as sync
    from hermes_cli import kanban_sync_own_writes as credits
    from hermes_cli.kanban_sync_apply_budget import _LIMIT
    from hermes_constants import get_hermes_home
    from hermes_cli.kanban_sync_apply_channel import Channel
    pipe = Channel(pipe, timeout=REQUEST_TIMEOUT_S)
    with bind_state(scope_for_profile(home), secrets={}, hydrate_secrets=False, terminal=False):
        conn = kbc.connect(Path(path))
        try:
            stat = Path(path).stat()
            if (stat.st_dev, stat.st_ino) != identity:
                raise ApplyWorkerLost('prefix database generation changed')
            from hermes_cli import kanban_sync_apply_receipts as receipts
            receipts.ensure(conn)
            with credits.credited(conn):
                pass  # install the same native optional recorder as the parent
            child_schema = _temp_schema(conn)
            if any(child_schema.get(name) != ddl for name, ddl in temp_schema.items()):
                raise ApplyWorkerLost('parent temporary schema is not the native recorder schema')
            pipe.send(('ready', str(get_hermes_home())))
            while (request := pipe.recv()) is not None:
                changes, cursor, kwargs, limit, credit, observers = request
                changes = [sync.RemoteChange(**change) for change in changes]
                token = _LIMIT.set(limit)
                try:
                    state = sync.sync_state(conn)
                    if state is None or (state['board_id'], state['gateway_id']) != board_identity:
                        raise ApplyWorkerLost('prefix database sync identity changed')
                    with receipts.staging(observers=observers, board=kwargs.get('board')), credits.credited(conn) if credit else contextlib.nullcontext():
                        result = sync.apply_remote_changes(conn, changes, new_cursor=cursor, observers=False, **kwargs)
                except Exception as exc:  # health: allow BLE001 -- exact local child error is returned, never treated as success
                    detail = {key: getattr(exc, key) for key in ('kind', 'uid') if hasattr(exc, key)}
                    pipe.send(('error', (type(exc).__name__, str(exc), detail)))
                else:
                    pipe.send(('applied', (_result_wire(result), credits.take(conn), sync.consume_dispatcher_wake())))
                finally:
                    _LIMIT.reset(token)
        except (EOFError, BrokenPipeError):
            return  # parent death closes the channel; never become an orphan sync loop
        finally:
            conn.close()
            pipe.close()
