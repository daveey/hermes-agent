"""Off-loop closure of the API adapter's routed response-store cache."""
from contextlib import nullcontext
import logging

logger = logging.getLogger('gateway.platforms.api_server')


def close_response_stores(adapter):
    """Fence cold acquisition before draining each store's in-flight operations."""
    lock = getattr(adapter, '_response_store_lock', None)
    with lock if lock is not None else nullcontext():
        adapter._response_stores_closed = True
        routed = getattr(adapter, '_response_stores', {})
        stores = [store for store in (getattr(adapter, '_response_store', None), *routed.values())
                  if store is not None]
        routed.clear()
    for store in stores:
        try:
            store.close()
        except Exception:  # health: allow BLE001 -- close every owned resource despite an individual close failure
            logger.debug('Failed to close response store', exc_info=True)


def close_adapter_stores(adapter):
    """One accepted worker owns the whole close chain, even if its waiter is cancelled."""
    from gateway.platforms import api_server_runs
    try:
        close_response_stores(adapter)
    finally:
        try:
            api_server_runs._close_run_state(adapter)
        finally:
            try:
                adapter._close_cached_session_dbs()
            except Exception:  # health: allow BLE001 -- terminal cleanup reports errors without dropping remaining resources
                logger.exception('Failed to close API session cache')
            adapter._app = None
