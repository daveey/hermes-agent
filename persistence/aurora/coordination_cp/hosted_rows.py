"""Fixed hosted row operations, shared by pure repository reducers."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from ...gateway.hosted_rooms import RoomHistoryExpiredError, RoomNotFoundError


def find(rows: Iterable[dict[str, Any]], **key: Any) -> dict[str, Any] | None:
    return next((row for row in rows if all(row[k] == v for k, v in key.items())), None)


def put(rows: list[dict[str, Any]], key: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
    row = find(rows, **key)
    if row is None:
        row = {**key, **values}
        rows.append(row)
    else:
        row.update(values)
    return row


def room(rows: dict[str, Any], room_id: str) -> dict[str, Any]:
    row = find(rows['hosted_rooms'], room_id=room_id)
    if row is None:
        if find(rows['hosted_room_retired_ids'], room_id=room_id) is not None:
            raise RoomHistoryExpiredError('Group Chat history expired; room_id remains permanently retired')
        raise RoomNotFoundError('hosted room not found')
    return row


def limit(rows: list[Any], count: int) -> list[Any]:
    # SQLite LIMIT: zero is empty, every negative value means unbounded.
    return rows if count < 0 else rows[:count]
