"""Explicit legacy repository fixtures, NOT public backend construction.

Label-only HTTP protocol tests exercise their adapters directly. Production
AuroraBackend always requires an existing physical owner; it cannot opt into
this test fixture or select SQLite when that owner is absent.
"""
from types import SimpleNamespace

from persistence.aurora._base import Context
from persistence.aurora._remote_registry import REMOTE_SERVED
from persistence.core.aio import AwaitableStore


def label_store(backend, scope, *, read_only=False):
    ctx = Context(backend.transport, scope, read_only, turn_leases=backend.turn_leases(scope))
    store = SimpleNamespace(scope=scope, read_only=read_only, executor=backend.executor,
                            capabilities=backend.capabilities)
    for name, cls in REMOTE_SERVED.items():
        setattr(store, name, cls(ctx))
    store.aio = AwaitableStore(store)
    return store
