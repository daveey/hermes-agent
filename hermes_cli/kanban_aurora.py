"""``hermes kanban`` against the Aurora control plane (active only when ``control_plane.url`` is set).

Every verb is a single REST call; nothing is cached or written to a local board database. Verbs
with no Aurora equivalent refuse instead of silently falling back to the local SQLite board.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable

from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError

_STATUS_ORDER = ("running", "ready", "todo", "blocked", "review", "triage", "scheduled", "done", "archived")


def _actor(args: argparse.Namespace) -> str:
    for attr in ("author", "created_by"):
        value = getattr(args, attr, None)
        if value:
            return str(value)
    try:
        from hermes_cli.profiles import current_profile_name
        return current_profile_name("user") or "user"
    except (ImportError, OSError, ValueError, KeyError):
        return "user"


def _emit(payload: Any, as_json: bool, text: str) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str) if as_json else text)


def _ids(args: argparse.Namespace) -> list[str]:
    ids = list(getattr(args, "task_ids", None) or [])
    if getattr(args, "task_id", None):
        ids.insert(0, args.task_id)
    ids.extend(getattr(args, "ids", None) or [])
    return ids


def _list(cli: ControlPlaneClient, args: argparse.Namespace) -> int:
    cards = cli.list_cards(status=getattr(args, "status", None), session=getattr(args, "session", None),
                           include_archived=bool(getattr(args, "archived", False)))
    if getattr(args, "assignee", None):
        cards = [c for c in cards if c.get("assignee") == args.assignee]
    rank = {s: i for i, s in enumerate(_STATUS_ORDER)}
    cards.sort(key=lambda c: (rank.get(str(c.get("status")), 99), -int(c.get("priority") or 0)))
    lines = [f"{c.get('id', '?'):<22} {c.get('status', '')!s:<10} {c.get('title', '')}" for c in cards]
    _emit(cards, bool(getattr(args, "json", False)), "\n".join(lines) or "(no cards)")
    return 0


def _show(cli: ControlPlaneClient, args: argparse.Namespace) -> int:
    card = cli.get_card(args.task_id)
    text = "\n".join([f"{card.get('id')}  [{card.get('status')}]  {card.get('title', '')}",
                      "", str(card.get("body") or "").rstrip(),
                      "", "operator actions: " + ", ".join(card.get("available_actions") or ("release", "archive"))])
    _emit(card, bool(getattr(args, "json", False)), text)
    return 0


def _create(cli: ControlPlaneClient, args: argparse.Namespace) -> int:
    body = args.body
    if getattr(args, "body_file", None):
        body = sys.stdin.read() if args.body_file == "-" else open(args.body_file, encoding="utf-8-sig").read()
    payload = {k: v for k, v in {
        "title": args.title, "body": body, "assignee": args.assignee, "tenant": args.tenant,
        "priority": args.priority, "parents": list(args.parent or []) or None,
        "idempotency_key": args.idempotency_key, "created_by": args.created_by or _actor(args),
        "skills": list(getattr(args, "skills", None) or []) or None, "max_retries": args.max_retries,
        "max_runtime": args.max_runtime, "status": "triage" if args.triage else args.initial_status,
        "model_override": args.model_override, "provider_override": args.provider_override,
    }.items() if v not in (None, "")}
    card = cli.create_card(payload)
    _emit(card, bool(getattr(args, "json", False)), f"Created {card.get('id')}")
    return 0


def _comment(cli: ControlPlaneClient, args: argparse.Namespace) -> int:
    text = " ".join(args.text)
    if getattr(args, "max_len", None):
        text = text[: args.max_len]
    cli.comment(args.task_id, text, author=_actor(args))
    print(f"Commented on {args.task_id}")
    return 0


def _action(action: str) -> Callable[[ControlPlaneClient, argparse.Namespace], int]:
    def run(cli: ControlPlaneClient, args: argparse.Namespace) -> int:
        if action == "archive" and getattr(args, "purge_ids", None):
            raise ControlPlaneError("archive --rm is not available on the Aurora control plane")
        reason = getattr(args, "reason", None)
        note = " ".join(reason) if isinstance(reason, list) else (reason or getattr(args, "note", None))
        extra: dict[str, Any] = {}
        if action == "complete":
            extra = {"result": args.result, "summary": args.summary or args.result,
                     "metadata": json.loads(args.metadata) if args.metadata else None}
        elif action == "block":
            extra = {"kind": getattr(args, "kind", None)}
        ids = _ids(args)
        if not ids:
            raise ControlPlaneError(f"{action}: no task id given")
        for card_id in ids:
            cli.card_action(card_id, action, actor=_actor(args), note=note, **extra)
            print(f"{action}: {card_id}")
        return 0
    return run


HANDLERS: dict[str, Callable[[ControlPlaneClient, argparse.Namespace], int]] = {
    "list": _list, "ls": _list, "show": _show, "create": _create, "comment": _comment,
    **{name: _action(name) for name in ("release", "archive", "unblock", "complete", "block", "reclaim")},
}


def run(args: argparse.Namespace, client: ControlPlaneClient | None = None) -> int:
    action = getattr(args, "kanban_action", None)
    handler = HANDLERS.get(action or "")
    if handler is None:
        print(f"kanban: {action!r} is not available on the Aurora control plane "
              f"(supported: {', '.join(sorted(HANDLERS))})", file=sys.stderr)
        return 2
    try:
        return int(handler(client or ControlPlaneClient(), args) or 0)
    except (ControlPlaneError, ValueError, OSError) as exc:
        print(f"kanban: {exc}", file=sys.stderr)
        return 1
