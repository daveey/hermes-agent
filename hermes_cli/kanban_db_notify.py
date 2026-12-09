"""Kanban helpers; local persistence and dispatch are retired in favor of Aurora."""

from __future__ import annotations

_NOTIFY_DELIVERY_MODES = ("notify", "notify+wake", "wake")

import json

import time

from pathlib import Path

from typing import Any

from typing import Iterable

from typing import Mapping

from typing import Optional

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Event

_SCALAR_TYPES = (str, int, float, bool)

def _sub_key(task_id: str, platform: str, chat_id: str, thread_id: Optional[str]) -> tuple:
    return (task_id, platform, chat_id, thread_id or "")

def _encode_notify_delivery_metadata(metadata: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Serialize platform send metadata stored on notification subscriptions."""
    if not isinstance(metadata, Mapping):
        return None
    clean = {
        str(key): value
        for key, value in metadata.items()
        if value is not None and isinstance(value, _SCALAR_TYPES)
    }
    if not clean:
        return None
    return json.dumps(clean, sort_keys=True, separators=(",", ":"))

def _decode_notify_delivery_metadata(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if not raw:
        return {}
    try:
        data = json.loads(str(raw))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, _SCALAR_TYPES)}

def add_notify_sub(conn: Any, *, task_id: str, platform: str, chat_id: str, thread_id: Optional[str]=None, user_id: Optional[str]=None, user_id_alt: Optional[str]=None, chat_type: Optional[str]=None, notifier_profile: Optional[str]=None, delivery_mode: Optional[str]=None, delivery_metadata: Optional[Mapping[str, Any]]=None) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _notify_profile_filter(
    notifier_profiles: Optional[Iterable[str]],
    *,
    include_unowned: bool,
) -> tuple[str, list[str]]:
    """Build an optional SQL predicate for notification profile ownership."""
    if notifier_profiles is None:
        return "", []

    profiles = sorted({str(p).strip() for p in notifier_profiles if str(p).strip()})
    clauses: list[str] = []
    params: list[str] = []
    if profiles:
        clauses.append("notifier_profile IN (" + ",".join("?" for _ in profiles) + ")")
        params.extend(profiles)
    if include_unowned:
        clauses.append("notifier_profile IS NULL OR notifier_profile = ''")
    if not clauses:
        return "0", []
    return "(" + ") OR (".join(clauses) + ")", params

def list_notify_subs(conn: Any, task_id: Optional[str]=None, *, notifier_profiles: Optional[Iterable[str]]=None, include_unowned: bool=False) -> list[dict]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def count_notify_subs(db_path: Optional[Path]=None, *, board: Optional[str]=None, notifier_profiles: Optional[Iterable[str]]=None, include_unowned: bool=False, platform: Optional[str]=None, chat_id: Optional[str]=None, thread_id: Optional[str]=None) -> int:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def remove_notify_sub(conn: Any, *, task_id: str, platform: str, chat_id: str, thread_id: Optional[str]=None) -> bool:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def retarget_notify_subs(conn: Any, *, platform: str, from_chat_ids: Iterable[str], to_chat_id: str) -> int:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def purge_stale_done_notify_subs(conn: Any, *, max_age_days: int=30) -> int:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _notify_cursor(conn: Any, task_id: str, platform: str, chat_id: str, thread_id: Optional[str]) -> Optional[int]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def unseen_events_for_sub(conn: Any, *, task_id: str, platform: str, chat_id: str, thread_id: Optional[str]=None, kinds: Optional[Iterable[str]]=None) -> tuple[int, list[Event]]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def claim_unseen_events_for_sub(conn: Any, *, task_id: str, platform: str, chat_id: str, thread_id: Optional[str]=None, kinds: Optional[Iterable[str]]=None) -> tuple[int, int, list[Event]]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _cas_cursor(conn: Any, key: tuple, new_cursor: int, expected: int) -> Any:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def advance_notify_cursor(conn: Any, *, task_id: str, platform: str, chat_id: str, thread_id: Optional[str]=None, new_cursor: int) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def record_notify_ping(conn: Any, *, task_id: str, platform: str, chat_id: str, thread_id: Optional[str]=None, event_id: int) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def rewind_notify_cursor(conn: Any, *, task_id: str, platform: str, chat_id: str, thread_id: Optional[str]=None, claimed_cursor: int, old_cursor: int) -> bool:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

from hermes_cli import kanban_db as _kb
