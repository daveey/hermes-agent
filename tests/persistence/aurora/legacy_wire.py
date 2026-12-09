"""Explicit legacy repository fixtures, NOT public backend construction.

Label-only HTTP protocol tests exercise their adapters directly. Production
AuroraBackend always requires an existing physical owner; it cannot opt into
this test fixture or select SQLite when that owner is absent.
"""
from types import SimpleNamespace
from contextlib import contextmanager

from persistence.aurora._base import Context
from persistence.aurora._remote_registry import REMOTE_SERVED
from persistence.core.aio import AwaitableStore


def label_store(backend, scope, *, read_only=False, local=None):
    ctx = Context(backend.transport, scope, read_only, turn_leases=backend.turn_leases(scope))
    store = SimpleNamespace(scope=scope, read_only=read_only, executor=backend.executor,
                            capabilities=backend.capabilities)
    for name, cls in REMOTE_SERVED.items():
        setattr(store, name, cls(ctx))
    if local is not None:
        from tests.persistence.aurora.legacy._local_registry import LOCAL_SERVED

        for name, cls in LOCAL_SERVED.items():
            setattr(store, name, cls(local, ctx) if name in ("coordination", "bindings") else cls(local))
        store.close = local.close
    store.aio = AwaitableStore(store)
    return store

@contextmanager
def local_label_store(transport, scope):
    """Retained local-coordination compatibility test, never a public selector."""
    from persistence.aurora import AuroraBackend
    from tests.persistence.aurora.legacy._local import LocalCoordination

    backend = AuroraBackend(transport=transport)
    local = LocalCoordination(scope.profile_dir, read_only=False)
    try:
        yield label_store(backend, scope, local=local)
    finally:
        local.close()
        backend.close()