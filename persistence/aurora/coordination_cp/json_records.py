"""Typed top-level record edits preserving JSON1 text/duplicate-key semantics.

This is not a query evaluator. Callers name fixed document fields, supply JSON
value tokens, and publish only through their original graph transaction. Parsing
is iterative with the same 1000-container bound as extraction.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass

from .json_extract import _Frame, _Parser
from .json_numeric import real_text


@dataclass
class Field:
    key: str
    label: str
    value: str


def document(raw: str) -> tuple[str, list[Field] | None]:
    parser = _Parser(raw.split('\x00', 1)[0])
    parser.space()
    root = parser.raw[parser.pos:parser.pos+1]
    frames, tokens, fields = [], [], []
    key, label, start = '', '', 0
    while True:
        parser.space()
        char = parser.raw[parser.pos:parser.pos+1]
        if frames:
            frame = frames[-1]
            before = frame.state
            if len(frames) == 1 and root == '{' and before == 'after':
                fields.append(Field(key, label, ''.join(tokens[start:])))
            action = parser._advance(frame, tokens, True)
            if action == 'continue':
                if len(frames) == 1 and root == '{' and before == 'first' and frame.state == 'value':
                    key, label, start = frame.key, tokens[-2], len(tokens)
                continue
            if action == 'close':
                if tokens[-1] == ',':
                    tokens.pop()
                tokens.append(char)
                frames.pop()
                if not frames:
                    break
                continue
            frame.state = 'after'
        elif tokens:
            break
        if not char:
            raise ValueError('missing value')
        if char in '[{':
            if len(frames) >= 1000:
                raise ValueError('JSON depth')
            tokens.append(char)
            frames.append(_Frame(']' if char == '[' else '}'))
            parser.pos += 1
        else:
            tokens.append(parser._scalar(char).text)
            if not frames:
                break
    parser.space()
    if parser.pos != len(parser.raw):
        raise ValueError('trailing content')
    return ''.join(tokens), fields if root == '{' else None


def nested(raw: str, parent: str, key: str):
    """Object traversal does not parse JSON embedded in a string value."""
    _, fields = document(raw)
    if fields is None:
        return None
    selected = next((field.value for field in fields if field.key == parent), None)
    if selected is None or not selected.startswith('{'):
        return None
    from .json_extract import extract
    return extract(selected, key)


def scalar(value) -> str:
    if isinstance(value, float):
        if math.isnan(value):
            return 'null'
        if math.isinf(value):
            return '-9e999' if value < 0 else '9e999'
        return real_text(value)
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def edit(raw: str, *, sets: tuple[tuple[str, str], ...] = (), removes: tuple[str, ...] = ()) -> str:
    """Set raw JSON tokens, then remove fields; only the first duplicate changes."""
    canonical, fields = document(raw)
    if fields is None:
        return canonical
    for key, value in sets:
        found = next((field for field in fields if field.key == key), None)
        if found is None:
            fields.append(Field(key, scalar(key), value))
        else:
            found.value = value
    for key in removes:
        found = next((index for index, field in enumerate(fields) if field.key == key), None)
        if found is not None:
            fields.pop(found)
    return '{'+','.join(field.label+':'+field.value for field in fields)+'}'
