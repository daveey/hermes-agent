"""Validate coherent CP card cuts without inferring execution authority."""
from __future__ import annotations

from dataclasses import fields
from typing import Any

from ..authority.completions import CardSnapshot
from ..core.errors import PermanentStoreError


def snapshot(value: Any, *, store_id: str, profile_name: str,
             session_id: str, card_id: str) -> CardSnapshot:
    if not isinstance(value, dict) or set(value) != {f.name for f in fields(CardSnapshot)}:
        raise PermanentStoreError("aurora completions: invalid card snapshot fields")
    expected = dict(store_id=store_id, profile_name=profile_name, session_id=session_id, card_id=card_id)
    if any(value[k] != v or type(value[k]) is not str for k, v in expected.items()):
        raise PermanentStoreError("aurora completions: foreign card snapshot")
    if (type(value['revision']) is not int or value['revision'] < 0
            or value['runs_complete'] is not True or value['events_complete'] is not True):
        raise PermanentStoreError("aurora completions: incomplete card snapshot")
    card = value['card']
    if (not isinstance(card, dict) or card.get('id') != card_id
            or type(card.get('version')) is not int or card['version'] != value['revision']):
        raise PermanentStoreError("aurora completions: inconsistent card snapshot")
    data = dict(value)
    for key in ('runs', 'events', 'holds', 'asks'):
        rows = data[key]
        if (not isinstance(rows, list) or len(rows) > 10000
                or any(not isinstance(row, dict) or row.get('card_id') != card_id for row in rows)):
            raise PermanentStoreError("aurora completions: invalid card snapshot rows")
        data[key] = tuple(rows)
    return CardSnapshot(**data)
