"""Test-only tagged-cell codec for the fake CP wire (the production SQLite-cell codec was retired)."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re

from persistence.aurora._worker_graph_rows import bad


def scalar(value):
    try:
        if type(value) is not list or len(value) != 2:
            raise ValueError('cell shape')
        tag, raw = value
        if tag == 'null' and raw is None:
            return None
        if type(raw) is not str:
            raise ValueError('cell spelling')
        if tag == 'text':
            raw.encode('utf-8', errors='strict')
            return raw
        if tag == 'integer' and re.fullmatch(r'0|-?[1-9][0-9]*', raw):
            result = int(raw)
            if -(2**63) <= result < 2**63:
                return result
        elif tag == 'real':
            result = float.fromhex(raw)
            if not math.isnan(result) and result.hex() == raw:
                return result
        elif tag == 'blob':
            result = base64.b64decode(raw, validate=True)
            if base64.b64encode(result).decode('ascii') == raw:
                return result
    except (ValueError, TypeError, UnicodeError, OverflowError) as exc:
        raise bad() from exc
    raise bad()


class OriginalObservation:
    def __init__(self, value):


def cell(value):
    if value is None:
        return ['null', None]
    if type(value) is str:
        return ['text', value]
    if type(value) is int:
        return ['integer', str(value)]
    if type(value) is float and not math.isnan(value):
        return ['real', value.hex()]
    if type(value) is bytes:
        return ['blob', base64.b64encode(value).decode('ascii')]
    raise bad()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()
