"""JSON5 scalar extraction without an SQL parser or database engine.

JSON1 accepts JSON5 on extraction but not on json_valid() without flags. Keep
that distinction, duplicate labels and container token spellings. Based on the
public-domain SQLite src/json.c JSONB text rendering rules.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from .json_numeric import json_number

_NUMBER = re.compile(r'[+-]?(?:0[xX][0-9a-fA-F]+|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)', re.ASCII)
_SPECIAL = re.compile(r'[+-]?(?:infinity|inf|qnan|snan|nan)', re.IGNORECASE)
_SPACE = ' \t\r\n\v\f\u00a0\ufeff\u1680\u2028\u2029\u202f\u205f\u3000' + ''.join(chr(c) for c in range(0x2000, 0x200b))
_ESCAPES = {c: '\\'+c for c in '"\\/bfnrt'} | {"'": "'", 'v': '\\u000b'}


@dataclass
class _Value:
    scalar: Any
    text: str


@dataclass
class _Frame:
    closing: str
    state: str = 'first'
    key: str = ''


class _Parser:
    def __init__(self, raw: str, *, strict: bool = False) -> None:
        self.raw, self.pos = raw, 0
        self.strict = strict

    def space(self) -> None:
        while self.pos < len(self.raw):
            if self.raw[self.pos] in (' \t\r\n' if self.strict else _SPACE):
                self.pos += 1
            elif not self.strict and self.raw.startswith('//', self.pos):
                end = self.raw.find('\n', self.pos+2)
                self.pos = len(self.raw) if end < 0 else end+1
            elif not self.strict and self.raw.startswith('/*', self.pos):
                end = self.raw.find('*/', self.pos+2)
                if end < 0:
                    raise ValueError('unterminated comment')
                self.pos = end+2
            else:
                break

    def escape(self) -> str:
        if self.pos >= len(self.raw):
            raise ValueError('unterminated escape')
        escaped = self.raw[self.pos]
        self.pos += 1
        if self.strict and escaped not in '"\\/bfnrtu':
            raise ValueError('JSON5 escape')
        if escaped in '\n\r\u2028\u2029':
            if escaped == '\r' and self.raw[self.pos:self.pos+1] == '\n':
                self.pos += 1
            return ''
        if escaped in _ESCAPES:
            return _ESCAPES[escaped]
        if escaped == '0':
            if self.raw[self.pos:self.pos+1].isdigit():
                raise ValueError('octal escape')
            return '\\u0000'
        if escaped in ('x', 'u'):
            length = 2 if escaped == 'x' else 4
            digits = self.raw[self.pos:self.pos+length]
            if len(digits) != length or any(c not in '0123456789abcdefABCDEF' for c in digits):
                raise ValueError('invalid hex escape')
            self.pos += length
            return '\\u' + ('00' if length == 2 else '') + digits
        raise ValueError('invalid escape')

    def string(self) -> tuple[str, str]:
        quote = self.raw[self.pos]
        if self.strict and quote != '"':
            raise ValueError('JSON5 string')
        self.pos += 1
        chunks = []
        while self.pos < len(self.raw):
            char = self.raw[self.pos]
            self.pos += 1
            if char == quote:
                text = '"'+''.join(chunks)+'"'
                return json.loads(text), text
            if char == '\\':
                chunks.append(self.escape())
            elif char == '"':
                chunks.append('\\"')
            elif ord(char) < 32:
                if self.strict:
                    raise ValueError('control in string')
                chunks.append(json.dumps(char)[1:-1])
            else:
                chunks.append(char)
        raise ValueError('unterminated string')

    def label(self) -> tuple[str, str]:
        self.space()
        if self.raw[self.pos:self.pos+1] in ('"', "'"):
            return self.string()
        if self.strict:
            raise ValueError('JSON5 label')
        escaped_start = self.raw[self.pos:self.pos+2] == '\\u'
        chunks, encoded = [], []
        while self.pos < len(self.raw):
            char = self.raw[self.pos]
            if char == '\\' and self.raw[self.pos:self.pos+2] == '\\u':
                self.pos += 1
                escape = self.escape()
                chunks.append(json.loads('"'+escape+'"'))
                encoded.append(escape)
                continue
            if char.isascii() and not (char.isalnum() or char in '_$'):
                break
            if char in _SPACE:
                break
            chunks.append(char)
            encoded.append(char)
            self.pos += 1
        token = ''.join(chunks)
        if not token or not escaped_start and token[0].isascii() and not (token[0].isalpha() or token[0] in '_$'):
            raise ValueError('invalid label')
        return token, '"'+''.join(encoded)+'"'

    def _advance(self, frame: _Frame, tokens: list[str], capture: bool) -> str:
        char = self.raw[self.pos:self.pos+1]
        if frame.state == 'after':
            if char == ',':
                self.pos += 1
                if capture:
                    tokens.append(',')
                frame.state = 'first'
                self.space()
                if self.strict and self.raw[self.pos:self.pos+1] == frame.closing:
                    raise ValueError('JSON5 trailing comma')
                return 'continue'
            if char != frame.closing:
                raise ValueError('missing delimiter')
        if frame.state in ('first', 'after') and char == frame.closing:
            self.pos += 1
            return 'close'
        if frame.state == 'first' and frame.closing == '}':
            frame.key, key_text = self.label()
            self.space()
            if self.raw[self.pos:self.pos+1] != ':':
                raise ValueError('missing colon')
            self.pos += 1
            if capture:
                tokens.extend((key_text, ':'))
            frame.state = 'value'
            return 'continue'
        return 'value'

    def value(self, field: str, *, object_only: bool = False) -> Any:
        # One explicit frame per container, one token buffer for the selected
        # value only. Never build a nested Python tree or copy subtree strings.
        frames: list[_Frame] = []
        tokens: list[str] = []
        selected_depth = 0
        found = False
        result = None
        root_started = False
        while True:
            self.space()
            char = self.raw[self.pos:self.pos+1]
            if frames:
                frame = frames[-1]
                action = self._advance(frame, tokens, bool(selected_depth))
                if action == 'continue':
                    continue
                if action == 'close':
                    if selected_depth:
                        if tokens[-1] == ',':
                            tokens.pop()
                        tokens.append(char)
                        if len(frames) == selected_depth:
                            result = ''.join(tokens)
                            tokens.clear()
                            selected_depth = 0
                    frames.pop()
                    if not frames:
                        return result
                    continue
                target = (len(frames) == 1 and frame.closing == '}'
                          and frame.key == field and not found)
                frame.state = 'after'
            else:
                if root_started:
                    return result
                root_started = True
                target = False
            if not char:
                raise ValueError('missing value')
            if char in '[{':
                if len(frames) >= 1000:
                    raise ValueError('JSON depth')
                if target:
                    found = True
                    if not object_only or char == '{':
                        selected_depth = len(frames)+1
                if selected_depth:
                    tokens.append(char)
                frames.append(_Frame(']' if char == '[' else '}'))
                self.pos += 1
                continue
            value = self._scalar(char)
            if selected_depth:
                tokens.append(value.text)
            if target:
                found, result = True, None if object_only else value.scalar
            if not frames:
                return result

    def _scalar(self, char: str) -> _Value:
        if char in ('"', "'"):
            scalar, text = self.string()
            return _Value(scalar, text)
        for literal, scalar in (('true', 1), ('false', 0), ('null', None)):
            if self.raw.startswith(literal, self.pos):
                self.pos += len(literal)
                return _Value(scalar, literal)
        return self.number()

    def number(self) -> _Value:
        special = _SPECIAL.match(self.raw, self.pos)
        if special:
            if self.strict:
                raise ValueError('JSON5 constant')
            token = special[0].lower()
            self.pos = special.end()
            if 'nan' in token:
                if token.startswith(('+', '-')):
                    raise ValueError('signed NaN')
                return _Value(None, 'null')
            negative = token.startswith('-')
            return _Value(-math.inf if negative else math.inf, '-9e999' if negative else '9e999')
        number = _NUMBER.match(self.raw, self.pos)
        if number is None:
            raise ValueError('invalid value')
        token = number[0]
        if self.strict and re.fullmatch(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?', token) is None:
            raise ValueError('JSON5 number')
        self.pos = number.end()
        negative = token.startswith('-')
        unsigned = token.lstrip('+-')
        if unsigned.lower().startswith('0x'):
            integer = int(unsigned, 0)
            if integer >= 1 << 64:
                raise ValueError('hex overflow')
            integer = -integer if negative else integer
            return _Value(integer if -(1 << 63) <= integer < 1 << 63 else float(integer), str(integer))
        if len(unsigned) > 1 and unsigned[0] == '0' and unsigned[1].isdigit():
            raise ValueError('leading zero')
        normalized = token.removeprefix('+')
        if unsigned.startswith('.'):
            normalized = ('-' if negative else '')+'0'+unsigned
        normalized = re.sub(r'\.(?=[eE]|$)', '.0', normalized)
        return _Value(json_number(normalized), normalized)


def extract(raw: str, field: str, *, strict: bool = False, object_only: bool = False) -> Any:
    if not isinstance(raw, str):
        raise TypeError('JSON text required')
    # Both json_extract and strict json_valid use JSON1's NUL-terminated text
    # parser. This affects evaluation only; never truncate the stored raw cell.
    parser = _Parser(raw.split('\x00', 1)[0], strict=strict)
    value = parser.value(field, object_only=object_only)
    parser.space()
    if parser.pos != len(parser.raw):
        raise ValueError('trailing content')
    return value
