"""Fixed retained process-startup decisions, not config or loaded-code closure.

Writers run only at the actual policy consumers; GET copies retained primitives.
No environment/config/paths are acquired by this observer. Unknown is not OFF,
policy is not eligibility, and neither is successful binding or lifetime coverage.
"""
import os
import sys
import threading

SPECS = {
    'annotation': ('HERMES_FACTS_ANNOTATION', '0', True),
    'board': ('HERMES_FACTS_BOARD', '1', True),
    'links': ('HERMES_FACTS_LINKS', '1', False),
    'tree': ('HERMES_FACTS_BOARD', '1', True),
    'sessions_early': ('HERMES_FACTS_SESSIONS', '1', True),
    'sessions_native': ('HERMES_FACTS_SESSIONS', '1', True),
}
SITES = tuple(SPECS)
_OFF = ('0', 'off', 'false', 'no')
_MISSING = object()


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
                             'decision_count': 0, 'evaluation_count': 0,
                             'input_key': None, 'input_present': None,
                             'default_used': None, 'default_policy': None,
                             'normalized_category': None, 'linux_gate': None,
                             'headless_gate': None} for site in SITES}

    def _refusal(self):
        if self._pid != os.getpid():
            return 'inherited'
        if not _supported():
            return 'unsupported_runtime'
        return None

    def decision(self, site, policy, eligible):
        try:
            return self._record(site, policy, eligible, None)
        except BaseException:  # health: allow BLE001 -- telemetry-only boundary must preserve product flow without logging private exceptions
            # Diagnostics must not replace product control flow, even when an
            # observer allocation fails. Never log/format the private exception.
            self._loss = True
            return False

    def evaluate(self, site, environ, *, platform=None, headless=True):
        """Consume the branch input once; retain categories, never its value.

        Observation refusal cannot change the existing startup branch. Shared
        keys are evaluated separately at each real consumer's startup phase.
        """
        if type(site) is not str or site not in SPECS:
            raise ValueError('unknown fixed startup site')
        key, default, needs_linux = SPECS[site]
        if needs_linux and type(platform) is not str:
            raise TypeError('platform must be string')
        raw = environ.get(key, _MISSING)
        present = raw is not _MISSING
        if not present:
            raw = default
        policy = raw.strip().lower() not in _OFF
        del raw
        linux = platform.startswith('linux') if needs_linux else None
        headless_gate = bool(headless) if site == 'sessions_early' else None
        eligible = policy and (not needs_linux or linux)
        if site == 'sessions_early':
            eligible = headless_gate and eligible
        try:
            receipt = {'input_key': key, 'input_present': present, 'default_used': not present,
                       'default_policy': default not in _OFF,
                       'normalized_category': 'other_enabled' if policy else 'explicit_off',
                       'linux_gate': linux, 'headless_gate': headless_gate,
                       'evaluation_count': 1}
            self._record(site, policy, eligible, receipt)
        except BaseException:  # health: allow BLE001 -- telemetry-only boundary must preserve product flow without logging private exceptions
            # Only observation is fail-open; consumption/parsing/gate errors
            # above remain the original caller's failures. Partial rows are not
            # usable evidence once this sticky loss latch is set.
            self._loss = True
        return policy, eligible

    def _record(self, site, policy, eligible, receipt):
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
            if receipt is not None:
                self._rows[site].update(receipt)
            return True
        except BaseException:  # health: allow BLE001 -- latch telemetry loss before unlock; callers preserve product flow without formatting private exceptions
            # A failed update may already have mutated the retained row. Publish
            # loss under the same lock so readers cannot certify it on unwind.
            self._loss = True
            raise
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


def evaluate(site, environ, *, platform=None, headless=True):
    return _registry.evaluate(site, environ, platform=platform, headless=headless)


def snapshot():
    return _registry.snapshot()
