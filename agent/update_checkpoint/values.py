"""Closed restart codec for the few non-JSON values in turn state.

No import paths, arbitrary classes, pickle, credentials or object dictionaries are
accepted. The tagged representation also preserves tuple/set/map key semantics.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import fields
from typing import Any

from agent.tool_guardrails import LoopCapConfig, ToolCallGuardrailConfig, ToolCallSignature, ToolGuardrailDecision

_RECORDS = {cls.__name__: cls for cls in (LoopCapConfig, ToolCallGuardrailConfig, ToolCallSignature, ToolGuardrailDecision)}


def encode(value: Any) -> Any:
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, (list, tuple, set, frozenset, deque)) and type(value) in (list, tuple, set, frozenset, deque):
        tag = type(value).__name__
        return [tag, [encode(item) for item in value], value.maxlen if isinstance(value, deque) else None]
    if type(value) is dict:
        return ["dict", [[encode(key), encode(item)] for key, item in value.items()]]
    if type(value).__name__ in _RECORDS and type(value) is _RECORDS[type(value).__name__]:
        return [type(value).__name__, {f.name: encode(getattr(value, f.name)) for f in fields(value)}]
    raise ValueError(f"unsupported checkpoint value: {type(value).__name__}")


def decode(value: Any) -> Any:
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if not isinstance(value, list) or len(value) not in (2, 3) or not isinstance(value[0], str):
        raise ValueError("invalid checkpoint value")
    tag, items = value[:2]
    if tag == "dict" and len(value) == 2:
        if type(items) is not list or any(type(pair) is not list or len(pair) != 2 for pair in items):
            raise ValueError("invalid checkpoint map body")
        result = {}
        for key, item in items:
            key = decode(key)
            try:
                hash(key)
            except TypeError as exc:
                raise ValueError("unhashable checkpoint key") from exc
            if key in result:
                raise ValueError("duplicate checkpoint key")
            result[key] = decode(item)
        return result
    if tag in _RECORDS and len(value) == 2 and type(items) is dict and set(items) == {f.name for f in fields(_RECORDS[tag])}:
        return _RECORDS[tag](**{key: decode(item) for key, item in items.items()})
    factories = {"list": list, "tuple": tuple, "set": set, "frozenset": frozenset}
    if tag in factories and len(value) == 3 and value[2] is None:
        if type(items) is not list:
            raise ValueError("invalid checkpoint sequence body")
        try:
            return factories[tag](decode(item) for item in items)
        except TypeError as exc:
            raise ValueError("unhashable checkpoint set member") from exc
    if tag == "deque" and len(value) == 3 and (value[2] is None or type(value[2]) is int and value[2] >= 0):
        if type(items) is not list or value[2] is not None and len(items) > value[2]:
            raise ValueError("checkpoint deque would lose history")
        return deque((decode(item) for item in items), maxlen=value[2])
    raise ValueError("invalid checkpoint tag")
