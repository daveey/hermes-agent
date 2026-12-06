"""Existing-ready observational attach, independent of writable lazy holders."""
from contextlib import contextmanager

from .._backend import translated
from .._holder import StoreHolder


@contextmanager
def original_source(store):
    store.require_open()
    # Never call holder(): its first writable use can create, migrate or repair
    # the evidence being observed. A read-only attach also checks readiness.
    with translated():
        holder = StoreHolder(store.store_path, read_only=True, check_drift=True)
        try:
            yield holder
        finally:
            holder.close()
