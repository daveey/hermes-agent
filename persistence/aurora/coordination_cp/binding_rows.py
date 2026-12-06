"""Pure receipt/lineage helpers; no store, HTTP, clock or process access."""
from __future__ import annotations

import json
from typing import Any

from ...sqlite.conversation._store.local import POLICY_PREFIX
from .json_extract import extract
from .transaction import GraphSnapshot


def raw_rows(state: GraphSnapshot) -> list[dict[str, Any]]:
    return state.authority['receipts']


def raw_get(state: GraphSnapshot, key: str) -> Any:
    return next((r['value'] for r in raw_rows(state) if r['key'] == key), None)


def raw_has(state: GraphSnapshot, key: str) -> bool:
    return any(r['key'] == key for r in raw_rows(state))


def raw_put(state: GraphSnapshot, key: str, value: str) -> None:
    row = next((r for r in raw_rows(state) if r['key'] == key), None)
    if row is None:
        raw_rows(state).append({'key': key, 'value': value})
    else:
        row['value'] = value


def raw_delete(state: GraphSnapshot, keys: set[str]) -> None:
    raw_rows(state)[:] = [r for r in raw_rows(state) if r['key'] not in keys]


def target(state: GraphSnapshot, session_id: str) -> dict[str, Any] | None:
    return next((r for r in state.authority['targets'] if r['session_id'] == session_id), None)


def lineage_owner(state: GraphSnapshot, session_id: str) -> str:
    row = target(state, session_id)
    if row is not None and row['owner_id']:
        owner = row['owner_id']
        if owner == session_id:
            return session_id
        try:
            lineage = json.loads(raw_get(state, POLICY_PREFIX+owner)).get('lineage')
        except (ValueError, TypeError, AttributeError):
            lineage = None
        if isinstance(lineage, list) and session_id in lineage:
            return owner
    # The original GLOB predicate takes SQLite's binary key-index walk.
    for row in sorted(raw_rows(state), key=lambda row: row['key']):
        if not row['key'].startswith(POLICY_PREFIX):
            continue
        try:
            receipt = json.loads(row['value'])
        except (ValueError, TypeError):
            continue
        if not isinstance(receipt, dict):
            continue
        lineage = receipt.get('lineage')
        if isinstance(lineage, list) and session_id in lineage:
            return row['key'][len(POLICY_PREFIX):]
    return session_id


def permanent_fence(raw: str) -> str:
    """JSON1 json_remove(value, '$.expires') for a strict-valid fence.

    Preserve duplicate labels, literal number spellings and string escapes.
    The parser is iterative; minification and splitting never decode containers.
    Invalid JSON is unchanged, as under the original json_valid guard.
    """
    try:
        extract(raw, 'expires', strict=True)
    except (ValueError, TypeError, IndexError):
        return raw
    # json_remove evaluates only JSON1's NUL-terminated input. Returning its
    # canonical rewrite differs intentionally from preserving an untouched cell.
    text = _compact(raw.split('\x00', 1)[0])
    if not text.startswith('{') or text == '{}':
        return text
    parts = _members(text)
    for index, part in enumerate(parts):
        # Decode only the first quoted label, not the (possibly deeply nested)
        # value. JSONDecoder.raw_decode stops before the colon.
        key, _ = json.JSONDecoder().raw_decode(part)
        if key == 'expires':
            del parts[index]
            break
    return '{'+','.join(parts)+'}'

def _compact(raw: str) -> str:
    compact, quoted, escaped = [], False, False
    for char in raw:
        if quoted:
            compact.append(char)
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
            compact.append(char)
        elif char not in ' \t\r\n':
            compact.append(char)
    return ''.join(compact)


def _members(text: str) -> list[str]:
    parts, start, depth, quoted, escaped = [], 1, 0, False, False
    for index in range(1, len(text)-1):
        char = text[index]
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '[{':
            depth += 1
        elif char in ']}':
            depth -= 1
        elif char == ',' and depth == 0:
            parts.append(text[start:index])
            start = index+1
    parts.append(text[start:-1])
    return parts
