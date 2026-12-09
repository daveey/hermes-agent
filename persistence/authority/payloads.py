"""Stored receipt text and JSON normalization, including legacy Unicode rules."""

from __future__ import annotations

import json
from persistence.core.canonical import canonical_json


def _sqlite_text(text: str) -> str:
    """JSON text for a stored result or receipt, bindable by SQLite.

    SQLite binds TEXT strictly as UTF-8, so a lone UTF-16 surrogate (tool output decoded with
    ``surrogateescape``, a provider's split emoji) would fail the settlement write (#144413). A split
    surrogate pair is re-joined into its character and an unpaired surrogate becomes U+FFFD; the
    transcript store replaces both halves of a split pair instead. Text that encodes is returned as is."""
    if text.isascii():
        return text
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        return text.encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'replace')
    return text


def _sqlite_payload_json(value: dict) -> str:
    """``canonical_json(value)``, bindable by SQLite: when the canonical text holds a surrogate, the same
    value is stored with every non-ASCII character escaped. ``json.loads`` of the stored row keeps a lone
    surrogate and returns a split pair as its character; admission digests are derived from that decoded
    value, so a pair and its character are one retry identity."""
    encoded = canonical_json(value)
    if encoded.isascii():
        return encoded
    try:
        encoded.encode('utf-8')
    except UnicodeEncodeError:
        return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return encoded
