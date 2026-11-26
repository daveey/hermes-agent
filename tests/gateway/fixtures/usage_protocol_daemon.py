"""Exercise staged v2 via the real daemon/worker socket; NOT production activation."""
import runpy

from gateway import session_managed_worker as managed

bootstrap = managed._bootstrap


def staged_bootstrap(*args, **kwargs):
    frame = bootstrap(*args, **kwargs)
    if frame['policy']['kanban_json'] is not None:
        frame['usage_protocol'] = 2
    return frame


managed._bootstrap = staged_bootstrap
runpy.run_module('gateway.run', run_name='__main__')
