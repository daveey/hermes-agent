"""Fixed retained process-startup decisions, not config or loaded-code closure.

Writers run only at the actual policy consumers; GET copies retained primitives.
No environment/config/paths are acquired by this observer. Unknown is not OFF,
policy is not eligibility, and neither is successful binding or lifetime coverage.
"""
import os
import sys
import threading

SITES = ('annotation', 'board', 'links', 'tree', 'sessions_early', 'sessions_native')


def _supported():
    # Plain sticky booleans avoid Event.set's blocking Condition acquisition.
    # No hard real-time guarantee: the GIL and scheduler still govern execution.
    return (sys.implementation.name == 'cpython' and
            getattr(sys, '_is_gil_enabled', lambda: True)())


class Registry:
    """One process incarnation; overlap/duplicate/lost writes invalidate forever.

    A true write is not a health certificate: another writer can concurrently
    latch loss. Consumers use snapshot(), never a writer's return as admission.
    Forked inheritors refuse before touching a possibly inherited lock.
    """
    def __init__(self):
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._loss = False
        self._invalid = False
        self._rows = {site: {'site': site, 'policy': None, 'eligible': None,
                             'decision_count': 0} for site in SITES}

    def _refusal(self):
        if self._pid != os.getpid():
            return 'inherited'
        if not _supported():
            return 'unsupported_runtime'
        return None

    def decision(self, site, policy, eligible):
        if self._refusal() is not None:
            return False
        if not self._lock.acquire(blocking=False):
            self._loss = True
            return False
        try:
            if self._loss or self._invalid:
                return False
            if (type(site) is not str or site not in SITES or
                    type(policy) is not bool or type(eligible) is not bool or
                    (eligible and not policy) or self._rows[site]['decision_count']):
                self._invalid = True
                return False
            self._rows[site].update(policy=policy, eligible=eligible, decision_count=1)
            return True
        finally:
            self._lock.release()

    def snapshot(self):
        result = {'schema_version': 1, 'scope': 'process_startup_policy',
                  'full_provenance': False, 'binding_coverage': 'unobserved',
                  'effective_config_coverage': 'unobserved',
                  'loaded_closure': 'unobserved'}
        reason = self._refusal()
        if reason is not None:
            return {**result, 'state': 'unavailable', 'reason': reason}
        if not self._lock.acquire(blocking=False):
            return {**result, 'state': 'unavailable', 'reason': 'busy'}
        try:
            loss, invalid = self._loss, self._invalid
            return {**result, 'state': 'invalid' if loss or invalid else 'observed',
                    'reason': 'event_loss' if loss else 'invalid_event' if invalid else None,
                    'sites': [dict(self._rows[site]) for site in SITES]}
        finally:
            self._lock.release()


_registry = Registry()


def decision(site, policy, eligible):
    return _registry.decision(site, policy, eligible)


def snapshot():
    return _registry.snapshot()
