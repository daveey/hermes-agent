"""Selected physical routing publication; only definitive CAS refusal retries.

Unselected routing never enters the write payload. The actual owner epoch is
checked in the read cut and again by CP while holding its original lock.
"""
from collections.abc import Mapping
from types import SimpleNamespace
import time

from ...core.errors import AuthorityRefusal
from .._worker_graph_rows import TABLES, bad, revision, rows
from .origin_routing import select
from .transaction import CONFLICT_ATTEMPTS, retry_conflict


def _selection(selected, epoch, entries):
    if (type(epoch) is not int or not 0 < epoch < 2**63 or not isinstance(selected, Mapping)
            or not 0 < len(selected) <= 1000):
        raise bad()
    selected = dict(selected)
    if (any(not isinstance(value, str) or not value or len(value) > 1024 or '\x00' in value
            for pair in selected.items() for value in pair)
            or len(set(selected.values())) != len(selected) or not set(entries) <= set(selected.values())):
        raise bad()
    for sid, key in selected.items():
        if key in entries:
            select([dict(scope='', session_key=key, entry_json=entries[key])], sid, key)
    return selected


def _read(client, epoch):
    response = client.call('authority/read')
    tables = [table for table in TABLES if table.domain == 'authority']
    if response.keys() != {'revision', *(table.label for table in tables)}:
        raise bad()
    clock = revision(response['revision'])
    authority = {table.label: rows(response[table.label], table) for table in tables}
    epochs = authority['epochs']
    if len(epochs) != 1 or epochs[0]['singleton'] != 1 or epochs[0]['epoch'] != epoch:
        raise AuthorityRefusal('stale_epoch', field='selected_routing')
    return clock, authority


def replace(transaction, entries, *, selected, epoch, routing_scope, retired):
    selected = _selection(selected, epoch, entries)
    with transaction._lock:
        transaction.ensure_open(write=True)
        for attempt in range(CONFLICT_ATTEMPTS):
            clock, authority = _read(transaction.client, epoch)
            state, now = SimpleNamespace(authority=authority), time.time()
            rejected = {key for key, entry in entries.items() if retired(state, key, entry, now)}
            wanted = {key: entry for key, entry in entries.items() if key not in rejected}
            transaction.ensure_open(write=True)
            try:
                ack = transaction.client.call('routing/replace-selected', epoch=epoch,
                    expected_revision=clock, routing_scope=routing_scope, selected=selected, entries=wanted)
            except AuthorityRefusal as exc:
                if retry_conflict(exc, attempt):
                    continue
                raise
            if (ack.keys() != {'revision', 'changed'} or type(ack['changed']) is not bool
                    or type(ack['revision']) is not int or ack['revision'] != clock + int(ack['changed'])):
                # CP may already have committed. Do not turn bad ACK into replay.
                raise bad()
            return rejected
    raise AssertionError('unreachable bounded selected routing transition')
