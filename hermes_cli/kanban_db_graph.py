"""Kanban helpers; local persistence and dispatch are retired in favor of Aurora."""

from __future__ import annotations

import time

from typing import Any, Optional

def inherit_creator_origin(conn: Any, task_id: str, creator_task_id: Optional[str], *, created_at: int) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def initial_task_state(conn: Any, parents: tuple[str, ...], initial_status: str, triage: bool, tenant: Optional[str]) -> tuple[str, Optional[str]]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _validate_children_graph(children: list) -> None:
    """DB-free shape check + Kahn's cycle check on the sibling graph (a cycle
    would deadlock every involved child in ``todo`` forever)."""
    for idx, child in enumerate(children):
        if not isinstance(child, dict):
            raise ValueError(f"child[{idx}] is not a dict")
        title = child.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"child[{idx}].title is required")
        parents_idx = child.get("parents") or []
        if not isinstance(parents_idx, list):
            raise ValueError(f"child[{idx}].parents must be a list")
        for p in parents_idx:
            if not isinstance(p, int) or p < 0 or p >= len(children):
                raise ValueError(f"child[{idx}].parents[{p}] is not a valid index into children")
            if p == idx:
                raise ValueError(f"child[{idx}] cannot list itself as a parent")

    in_deg = [0] * len(children)
    adj: list[list[int]] = [[] for _ in children]
    for i, c in enumerate(children):
        for p in (c.get("parents") or []):
            adj[p].append(i)
            in_deg[i] += 1
    queue = [i for i in range(len(children)) if in_deg[i] == 0]
    seen = 0
    while queue:
        seen += 1
        for nb in adj[queue.pop()]:
            in_deg[nb] -= 1
            if in_deg[nb] == 0:
                queue.append(nb)
    if seen != len(children):
        raise ValueError("cyclic dependency detected in decomposed children list")

def decompose_triage_task(conn: Any, task_id: str, *, root_assignee: Optional[str], children: list[dict], author: Optional[str]=None, auto_promote: bool=True) -> Optional[list[str]]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _insert_decomposed_child(conn: Any, root_id: str, root_row: Any, child: dict, author: Optional[str], now: int) -> str:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')
