"""Short feed writer reservations and cooperative outbox service between them.

The atomic apply API remains available for repair callers. Feed callers commit
ordered prefixes, each with its cursor. No cursor is advanced past an uncommitted
row. SQLite VM deadlines abort oversized batches; retry halves them, and a single
oversized row gets one fresh reservation after yielding: a deadline also counts
GIL contention/descheduling, so a singleton interrupt need not mean a poison row.
Persistent singleton exhaustion still fails closed with its exact feed identity.
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import sqlite3
import threading
import time
from itertools import pairwise
from typing import Any

MAX_ROWS = 32
MAX_TRANSACTION_S = 0.25
PUSH_INTERVAL_S = 5.0
WRITER_YIELD_S = 0.1
_LIMIT: contextvars.ContextVar[Any] = contextvars.ContextVar("sync_apply_limit", default=None)
_DEADLINE: contextvars.ContextVar[Any] = contextvars.ContextVar("sync_apply_deadline", default=None)
_SERVICE: contextvars.ContextVar[Any] = contextvars.ContextVar("sync_pull_service", default=None)
_YIELD = threading.Event()


class ApplyBudgetExceeded(sqlite3.OperationalError):
    """A rolled-back feed batch exceeded its writer budget."""


def check_budget():
    deadline = _DEADLINE.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise ApplyBudgetExceeded("feed transaction exceeded writer budget")


@contextlib.contextmanager
def transaction_budget(conn):
    """Installed only after BEGIN, removed before rollback/COMMIT.

    This bounds SQLite VM work and checks Python-side work at transaction exit.
    OS scheduling, fsync and one SQLite opcode are not preemptible wall-time
    guarantees. No networking belongs inside the apply transaction.
    """
    limit = _LIMIT.get()
    if limit is None:
        yield
        return
    deadline = time.monotonic() + limit
    token = _DEADLINE.set(deadline)
    interrupted = False
    def expired():
        return time.monotonic() >= deadline
    def progress():
        nonlocal interrupted
        if expired():
            interrupted = True
            return True
        return False
    conn.set_progress_handler(progress, 1000)
    try:
        yield
        if expired():
            raise ApplyBudgetExceeded("feed transaction exceeded writer budget")
    except sqlite3.OperationalError as exc:
        # Nested SQL interrupted inside a Python UDF loses SQLite's outer
        # 'interrupted' message. Retain the progress handler's actual decision.
        if interrupted or (expired() and "interrupted" in str(exc)):
            raise ApplyBudgetExceeded("feed transaction exceeded SQLite VM budget") from exc
        raise
    finally:
        conn.set_progress_handler(None, 0)
        _DEADLINE.reset(token)


@contextlib.contextmanager
def push_service(callback):
    """A round supplies a non-transactional, existing-policy send opportunity."""
    token = _SERVICE.set([callback, time.monotonic()])
    try:
        yield
    finally:
        _SERVICE.reset(token)


def service_pushes():
    service = _SERVICE.get()
    if service is not None and time.monotonic() - service[1] >= PUSH_INTERVAL_S:
        service[0]()
        service[1] = time.monotonic()


def round_pushes(live, hub, slug, gateway, mode, result, evidence):
    from hermes_cli import kanban_sync_client as client
    def send():
        try:
            client._send(live, hub, slug, gateway, mode, result, after_pull=False, before_head=True, seen=evidence)
        except (client.HubError, OSError, client.SyncUnavailable, client.ReplayFault) as exc:
            client._log.info("kanban sync: %s interleaved push failed (%s)", slug, exc)
    return push_service(send)


def apply_page(conn, changes, *, new_cursor, **kwargs):
    if conn.in_transaction:
        raise RuntimeError("bounded feed apply requires its own writer reservations")
    from hermes_cli import kanban_containment_replica as containment
    from hermes_cli.kanban_sync_apply_receipts import recover
    recovered = recover(conn)
    # Establish conservative holds for every certified receipt before any prefix
    # can publish readiness. Releases remain held until their event is applied.
    from hermes_cli import kanban_home_feed as home_feed
    containment.prepare_apply(conn, [ch for ch in changes if not home_feed.blocked(conn, ch)]
                              if home_feed.active(conn) else changes)
    from hermes_cli.kanban_sync_apply_worker import page_worker
    with page_worker(conn):
        result = _apply_page(conn, changes, new_cursor=new_cursor, **kwargs)
    result.status_changed = {**recovered, **result.status_changed}
    return result


def _apply_page(conn, changes, *, new_cursor, **kwargs):
    from hermes_cli import kanban_db_sync as sync
    if conn.in_transaction:
        raise RuntimeError("bounded feed apply requires its own writer reservations")
    # A feed is strictly ordered; snapshots/repair sequences use the atomic API.
    ordered = all(a.seq < b.seq for a, b in pairwise(changes))
    result = sync.ApplyResult(cursor=new_cursor)
    offset, size = 0, 1 if kwargs.get('home_replay_id') is not None else MAX_ROWS
    singleton_retried = False
    while offset < len(changes) or (not changes and offset == 0):
        service_pushes()
        batch = changes[offset:offset + size]
        if offset + len(batch) < len(changes) and (not ordered or not 0 < batch[-1].seq < new_cursor):
            raise ValueError("feed prefix requires ordered sequence cursors below page next")
        cursor = new_cursor if offset + len(batch) == len(changes) else batch[-1].seq
        token = _LIMIT.set(MAX_TRANSACTION_S)
        wall, cpu = time.monotonic(), time.thread_time()
        try:
            from hermes_cli.kanban_sync_apply_worker import apply_prefix
            applied = apply_prefix(conn, batch, new_cursor=cursor, **kwargs)
        except ApplyBudgetExceeded as exc:
            # Log identities/timings only, never expanded SQL, fields or attachment bytes.
            identity = (f"seq={batch[0].seq}..{batch[-1].seq} table={batch[0].table} "
                        f"uid={batch[0].uid!r:.128}" if batch else f"replay={kwargs.get('home_replay_id')}")
            detail = (f"rows={len(batch)} {identity} cursor={cursor} "
                      f"wall_s={time.monotonic() - wall:.3f} cpu_s={time.thread_time() - cpu:.3f}")
            if len(batch) <= 1:
                if singleton_retried:
                    raise ApplyBudgetExceeded(f"{exc}; {detail}") from exc
                singleton_retried = True
                size = 1
            else:
                size = max(1, len(batch) // 2)
            logging.getLogger(__name__).info("feed budget retry %s next_rows=%s", detail, size)
            _YIELD.wait(WRITER_YIELD_S)
            continue
        finally:
            _LIMIT.reset(token)
        result.applied += applied.applied
        result.deferred += applied.deferred
        result.skipped += applied.skipped
        result.skipped_echo += applied.skipped_echo
        result.status_changed.update(applied.status_changed)
        offset += len(batch)
        singleton_retried = False
        if not batch:
            break
        # SQLite does not promise FIFO writer admission. Give an already-waiting
        # dispatcher a real scheduling window, not an immediate reacquisition.
        _YIELD.wait(WRITER_YIELD_S)
    service_pushes()
    return result
