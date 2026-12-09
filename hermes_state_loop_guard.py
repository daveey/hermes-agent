"""Flag blocking Aurora persistence calls made on an asyncio event-loop thread.

Off by default. Wrap the transport's real synchronous HTTP request only when the
existing gateway.sessiondb_loop_guard option enables warning, record or raise.
The guard never installs or imports a local storage backend.
"""
import asyncio
import logging
import os
import sys
import threading
import traceback

logger = logging.getLogger(__name__)

CONFIG_KEY = 'gateway.sessiondb_loop_guard'
_MODES = ('warn', 'raise', 'record')
_RECORD_MAX = 2000

_state = {'mode': None}
_records: list = []
_warned: set = set()
_lock = threading.Lock()


class LoopSessionDBCall(RuntimeError):
    """A SessionDB storage call ran on an event-loop thread (``gateway.sessiondb_loop_guard: raise``)."""


def _on_event_loop():
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _caller(stack):
    """The innermost frame outside the store and this guard: the code that made the call."""
    from hermes_cli._startup_fast import project_root_str
    here = os.path.normcase(project_root_str())
    backend = os.path.join(here, 'persistence')
    for frame in reversed(stack):
        name = os.path.basename(frame.filename)
        folder = os.path.normcase(os.path.realpath(os.path.dirname(frame.filename)))
        if folder == here and (name.startswith('hermes_state') or name == 'contextlib.py'):
            continue
        if folder == backend or folder.startswith(backend + os.sep):
            continue
        if name == 'contextlib.py':
            continue
        return frame
    return stack[-1]


def _check(kind):
    mode = _state['mode']
    if mode is None or not _on_event_loop():
        return
    stack = traceback.extract_stack()[:-2]
    caller = _caller(stack)
    site = f'{caller.filename}:{caller.lineno}'
    if mode == 'raise':
        raise LoopSessionDBCall(f'SessionDB {kind} on the event-loop thread from {site}')
    with _lock:
        if mode == 'record':
            if len(_records) < _RECORD_MAX:
                _records.append({'kind': kind, 'site': site, 'function': caller.name,
                                 'thread': threading.current_thread().name, 'stack': stack})
            return
        if site in _warned:
            return
        _warned.add(site)
    logger.warning('SessionDB %s on the event-loop thread from %s (%s):\n%s', kind, site, caller.name,
                   ''.join(traceback.format_list(stack[-12:])))


def install(mode):
    """Guard the actual blocking Aurora transport request, preserving off-loop use."""
    if mode not in _MODES:
        logger.warning('%s=%r is not one of %s; guard not installed', CONFIG_KEY, mode, '/'.join(_MODES))
        return _state['mode']
    from persistence.aurora._transport import AuroraTransport
    if not getattr(AuroraTransport, '_loop_guard_installed', False):
        request = AuroraTransport._request

        def guarded_request(self, method, *args, **kwargs):
            _check('read' if method.upper() == 'GET' else 'request')
            return request(self, method, *args, **kwargs)

        guarded_request.__wrapped__ = request
        AuroraTransport._request = guarded_request
        AuroraTransport._loop_guard_installed = True
    _state['mode'] = mode
    return mode


def uninstall():
    """Restore the Aurora request method and reset diagnostic state (tests)."""
    from persistence.aurora._transport import AuroraTransport
    if getattr(AuroraTransport, '_loop_guard_installed', False):
        AuroraTransport._request = AuroraTransport._request.__wrapped__
        AuroraTransport._loop_guard_installed = False
    _state['mode'] = None
    clear()


def recorded():
    with _lock:
        return list(_records)


def clear():
    with _lock:
        _records.clear()
        _warned.clear()


def install_from_config(cfg):
    """Gateway startup hook: install in the mode ``gateway.sessiondb_loop_guard`` names in the raw
    config.yaml mapping *cfg*; unset, empty, ``off`` or false does nothing."""
    gateway = cfg.get('gateway') if isinstance(cfg, dict) else None
    value = gateway.get('sessiondb_loop_guard') if isinstance(gateway, dict) else None
    mode = str(value).strip().lower() if value not in (None, False) else ''
    if mode in ('', 'off', 'false', 'none'):
        return None
    mode = install(mode)
    if mode is not None:
        print(f'[gateway] {CONFIG_KEY}={mode}: SessionDB calls on the event loop are flagged', file=sys.stderr)
    return mode
