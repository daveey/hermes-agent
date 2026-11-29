"""Ordinary owner-instructed release; tool args never supply identity or proof."""
import json

SCHEMA = {"name": "kanban_release", "description": (
    "Release an ordinary stopped card on its owner's live instruction. "
    "Requires the owning chat's authenticated explicit user instruction. "
    "Newest user message must say 'release <task>' (10 more runs) or 'release <task> with N more runs'. "
    "Workers cannot self-authorize. Safety, containment, human-action holds and unrelated explicit caps stay; "
    "dependencies are preserved and release never completes work."),
    "parameters": {"type": "object", "properties": {
        "task_id": {"type": "string"}, "runs": {"type": "integer", "minimum": 1},
        "board": {"type": "string"}, "seen": {"type": "integer", "minimum": 1,
            "description": "Acknowledge the exact newest item printed by a previous read-first refusal in this same session; never authorization."}},
        "required": ["task_id"], "additionalProperties": False}}


def apply(args, *, gate=None):
    from tools import kanban_tools as kt
    from hermes_cli import kanban_owner_instruction as owner
    from hermes_cli.kanban_release import _Refusal
    if set(args) - {"task_id", "runs", "board", "seen"}:
        return {"ok": False, "refusal": "invalid", "message": "release accepts only task, runs, board and read acknowledgement"}
    try:
        with kt._board(args.get("board")) as (_, conn):
            return owner.release(conn, args["task_id"], runs=args.get("runs"), board=args.get("board"), seen=args.get("seen"), gate=gate)
    except _Refusal as exc:
        return {"ok": False, "refusal": exc.code, "message": str(exc)}
    except ValueError as exc:
        return {"ok": False, "refusal": "owner_instruction_refused", "message": str(exc)}


def handle(args, **kwargs):
    return json.dumps(apply(args))
