"""Decode exact original-cell CP cuts, never projected timestamp/JSON guesses.

This decoder remains on the exact-source receipt-validation path. Ordinary
listing and identity use listing_observation's bounded metadata and lazy facts;
those independent pages must never be passed to validate/adoption. A disjoint
CP typed_legacy response is not an exact cut and is deliberately refused here.
"""
from __future__ import annotations

import base64
import math
import re

from persistence.authority.receipt_codec import receipt_of
from .._worker_graph_rows import bad
from .original_compression import CompressionCut

_COLUMNS = frozenset({'id', 'parent_session_id', 'end_reason', 'model_config', 'source',
                      'created_source', 'session_key', 'ended_at', 'started_at', 'last_activity_at'})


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
        if (type(value) is not dict or value.keys() != {'sessions', 'messages', 'receipts'}
                or any(type(value[key]) is not list for key in value)
                or len(value['sessions']) > 10000 or len(value['messages']) > 100000
                or len(value['receipts']) > 10000):
            raise bad()
        sessions, messages, self.receipts = [], [], {}
        for row in value['sessions']:
            if type(row) is not dict or row.keys() != _COLUMNS:
                raise bad()
            sessions.append({key: scalar(cell) for key, cell in row.items()})
        for row in value['messages']:
            if type(row) is not dict or row.keys() != {'session_id', 'timestamp'} or type(row['session_id']) is not str:
                raise bad()
            messages.append(dict(session_id=row['session_id'], timestamp=scalar(row['timestamp'])))
        for row in value['receipts']:
            if (type(row) is not dict or row.keys() != {'key', 'value'} or type(row['key']) is not str
                    or row['value'] is not None and type(row['value']) is not str
                    or row['key'] in self.receipts):
                raise bad()
            self.receipts[row['key']] = row['value']
        self.cut = CompressionCut(sessions, messages)
        # Resume selection tests physical message presence, not a trusted epoch
        # or an active/display projection. NULL and malformed epochs count too.
        self.message_sessions = frozenset(row['session_id'] for row in messages)
        self.sessions = {row['id']: row for row in sessions}
        self.model_configs = {row['id']: row['model_config'] for row in sessions}

    def validate(self, receipt):
        return self.cut.validate(receipt_of(receipt), self.receipts)


def observe(client, session_id):
    return OriginalObservation(client.call('runtime/sessions/original-cells/read', session_id=session_id))