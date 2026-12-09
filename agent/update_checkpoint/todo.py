"""Exact TodoStore values without silently normalizing a restart snapshot."""
from typing import Any

from tools.todo_tool import TodoStore


def restore_todo(value: Any) -> TodoStore | None:
    if value is None:
        return None
    if (type(value) is not dict or value.keys() != {"todos", "revision"} or type(value["todos"]) is not list
            or type(value["revision"]) is not int or value["revision"] < 0):
        raise ValueError("invalid todo checkpoint")
    store = TodoStore()
    store.restore(value["todos"], revision=value["revision"])
    if store.snapshot() != value:
        raise ValueError("todo checkpoint would be normalized")
    return store


def capture_todo(agent: Any) -> dict[str, Any] | None:
    store = getattr(agent, "_todo_store", None)
    if store is None:
        return None
    if type(store) is not TodoStore:
        raise ValueError("unsupported todo store")
    value = store.snapshot()
    restore_todo(value)
    return value
