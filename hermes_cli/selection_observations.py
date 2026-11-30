"""Retained post-effect outcomes at three core selected-source consumers.

No config, paths, plugin identities, exceptions or source files are read here.
A code-object digest binds the actual calling frame, NOT source-file bytes or a
loaded-code closure. Only successful returns are observed: missing/failed work,
child launch, effective config, publication and OS lifetimes remain unobserved.
"""
import hashlib
import marshal
import os
import sys
import threading

from hermes_cli.startup_observations import _supported

SPECS = {
    'launch_command': ('runtime_command_constructed:v1', ('constructed',)),
    'config_backend': ('config_backend_selection_return:v1', ('file_selected', 'other_selected')),
    'plugin_api': ('plugin_api_helper_return:v1',
                   ('host_forward_returned', 'import_returned', 'routes_staged', 'route_helper_returned')),
}
MAX_COUNT = 2**63 - 1
MAX_CODE_BYTES = 65536
CONSUMERS = {
    'launch_command': ('hermes_cli._launchers', 'runtime_command'),
    'config_backend': ('hermes_cli.config_backend', 'get_config_backend'),
    'plugin_api': ('hermes_cli.web_server_dashboard', '_mount_one_plugin_api'),
}


class Registry:
    """Bounded by fixed sites/outcomes; busy, mutation or digest loss is sticky.

    Snapshot's observed state means retained partial outcomes only, never an
    admission certificate. Forked readers/writers refuse before taking a lock.
    """
    def __init__(self):
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._loss = False
        self._rows = {site: {'site': site, 'contract': contract, 'caller_code_sha256': None,
                             'outcomes': dict.fromkeys(outcomes, 0)}
                      for site, (contract, outcomes) in SPECS.items()}
        self._codes = {}

    def _refusal(self):
        if self._pid != os.getpid():
            return 'inherited'
        if not _supported():
            return 'unsupported_runtime'
        return None

    def _record(self, site, outcome, code):
        if self._refusal() is not None:
            return
        if not self._lock.acquire(blocking=False):
            self._loss = True
            return
        try:
            if self._loss:
                return
            row = self._rows[site]
            module_name, function_name = CONSUMERS[site]
            consumer = vars(sys.modules[module_name]).get(function_name)
            if getattr(consumer, '__code__', None) is not code:
                self._loss = True
                return
            if outcome not in row['outcomes'] or row['outcomes'][outcome] >= MAX_COUNT:
                self._loss = True
                return
            previous = self._codes.get(site)
            if previous is not None and previous is not code:
                self._loss = True
                return
            if previous is None:
                # Version >=3 embeds reference-count-dependent FLAG_REF bits.
                # v2 avoids changing identity as frames gain/lose references.
                encoded = marshal.dumps(code, 2)
                if len(encoded) > MAX_CODE_BYTES:
                    self._loss = True
                    return
                row['caller_code_sha256'] = hashlib.sha256(encoded).hexdigest()
                self._codes[site] = code
            row['outcomes'][outcome] += 1
        except Exception:  # health: allow BLE001 -- telemetry-only mutation/digest failures latch loss before unlock; never format private exceptions
            self._loss = True
        finally:
            self._lock.release()

    def snapshot(self):
        base = {'schema_version': 1, 'pid': self._pid, 'scope': 'successful_core_consumer_returns',
                'full_provenance': False, 'source_bytes_coverage': 'unobserved',
                'effective_config_coverage': 'unobserved', 'loaded_closure': 'unobserved',
                'publication_coverage': 'unobserved', 'os_lifetime_coverage': 'unobserved',
                'failed_or_missing_calls': 'unobserved',
                'producer_integrity': 'unverified',
                'code_digest_format': 'cpython_marshal_v2_sha256',
                'code_runtime': sys.implementation.cache_tag}
        reason = self._refusal()
        if reason:
            return {**base, 'state': 'unavailable', 'reason': reason}
        if not self._lock.acquire(blocking=False):
            return {**base, 'state': 'unavailable', 'reason': 'busy'}
        try:
            return {**base, 'state': 'invalid' if self._loss else 'observed',
                    'reason': 'event_loss' if self._loss else None,
                    'sites': [{**row, 'outcomes': dict(row['outcomes'])}
                              for row in self._rows.values()]}
        finally:
            self._lock.release()


_registry = Registry()


def record(site, outcome):
    """Call directly from the core consumer AFTER its effect, before returning.

    No arbitrary exception handling wraps the original effect. This narrow
    containment is not a guarantee against process termination/resource loss.
    """
    try:
        _registry._record(site, outcome, sys._getframe(1).f_code)
    except Exception:  # health: allow BLE001 -- observation cannot change an already completed product effect; retain sticky loss without formatting exceptions
        _registry._loss = True


def snapshot():
    return _registry.snapshot()
