"""Public read-only request inputs for SessionState; no plugin-specific imports. [daveey]

Providers receive home, tip, lineage and identity and return canonical request
views (including retired requests). Registration is scoped to the current home.
An unavailable reader must raise, never return an empty list. No reconciliation,
delivery or other writes belong in a reader. Disposal cannot remove a replacement.
"""
from __future__ import annotations

import logging
from copy import deepcopy
from pathlib import Path
from threading import RLock
from typing import Callable

_READERS: dict[tuple[str, str], tuple[object, Callable]] = {}
_LOCK = RLock()


def register_request_provider(name: str, reader: Callable) -> Callable[[], None]:
    from hermes_constants import get_hermes_home

    if not isinstance(name, str) or not name.strip() or not callable(reader):
        raise ValueError('request provider requires a name and callable')
    key = (str(get_hermes_home().resolve()), name)
    registration = (object(), reader)
    with _LOCK:
        _READERS[key] = registration

    def dispose():
        with _LOCK:
            if _READERS.get(key) is registration:
                del _READERS[key]

    return dispose


def collect_requests(home: Path, tip: str, lineage: list[str], identity: dict) -> tuple[list, dict]:
    with _LOCK:
        readers = [(name, entry[1]) for (owner, name), entry in _READERS.items()
                   if owner == str(home.resolve())]
    requests, errors = [], {}
    context = {'home': home, 'tip': tip, 'lineage': list(lineage), 'identity': deepcopy(identity)}
    for name, reader in readers:
        try:
            values = reader(deepcopy(context))
            if not isinstance(values, list) or any(not isinstance(r, dict) or
                    not isinstance(r.get('requestId'), str) or not r['requestId'] or
                    not isinstance(r.get('owner'), dict) for r in values):
                raise ValueError('request provider must return canonical request dictionaries in a list')
            requests.extend(deepcopy(values))
        except Exception as exc:  # provider boundary: preserve unavailable coverage, never certify empty
            logging.getLogger(__name__).warning('SessionState request reader %s failed', name, exc_info=True)
            errors['requests:' + name] = f'{type(exc).__name__}: {exc}'
    return requests, errors
