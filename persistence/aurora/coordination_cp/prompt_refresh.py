"""Original prompt-refresh counters in raw state_meta, not session model config."""
from __future__ import annotations

import re

from .binding_rows import raw_put
from .transaction import GraphTransaction

_PROFILE = 'prompt_refresh.epoch'
_SESSION = _PROFILE + ':'
_INTEGER = re.compile(r'[ \t\n\r\v\f]*([+-]?[0-9]+)')


def integer(raw: str | None) -> int | None:
    """SQLite CAST(TEXT AS INTEGER): ASCII decimal prefix, saturated signed int64.

    NULL stays NULL for MAX. Truncate leading zeros before int() so arbitrarily
    long retained source text does not hit Python's decimal conversion limit.
    """
    if raw is None:
        return None
    match = _INTEGER.match(raw)
    if match is None:
        return 0
    token = match[1]
    negative = token.startswith('-')
    digits = token.lstrip('+-').lstrip('0') or '0'
    limit = '9223372036854775808' if negative else '9223372036854775807'
    magnitude = int(limit) if (len(digits), digits) > (len(limit), limit) else int(digits)
    return -magnitude if negative else magnitude


class PromptRefresh:
    def __init__(self, transaction: GraphTransaction) -> None:
        self._transaction = transaction

    def epoch(self, session_id: str) -> int:
        def read(state):
            values = [integer(row['value']) for row in state.authority['receipts']
                      if row['key'] in (_PROFILE, _SESSION + session_id)]
            return max((value for value in values if value is not None), default=0)
        return self._transaction.run(read, write=False)

    def request(self, session_id: str | None) -> int:
        def update(state):
            values = [integer(row['value']) for row in state.authority['receipts']
                      if row['key'] == _PROFILE or row['key'].startswith(_SESSION)]
            value = max((item for item in values if item is not None), default=0) + 1
            raw_put(state, _PROFILE if session_id is None else _SESSION + session_id, str(value))
            return value
        return self._transaction.run(update, write=True)
