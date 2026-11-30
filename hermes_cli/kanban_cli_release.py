"""Manual release CLI handlers with per-card unread-thread refusals. [daveey]"""
from __future__ import annotations

import os
import sys

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_release_comments import UNREAD_EXIT, capture_refusal, cli_guard


def _seen_bulk_error(args, ids):
    return len(ids) > 1 and getattr(args, "seen_comment_id", None) is not None


def _caller_identity(args):
    from hermes_cli.kanban_comment_writer import cli_comment_writer
    force = bool(getattr(args, "force", False))
    writer = ("human", None, "operator-force") if force else cli_comment_writer()
    return force, writer, writer[0] == "human"


def cmd_unblock(args):
    from hermes_cli.kanban_cli_actor import cli_actor
    from hermes_cli.kanban_shared_blockers import unblock_verdict
    force, writer, is_human = _caller_identity(args)
    if os.environ.get("HERMES_KANBAN_TASK") and not force:
        return cli._err("kanban unblock is orchestrator-only; workers must hand off their assigned task")
    ids, rc = cli._require_ids(args, cli._REASON_FLAG_HINT)
    if rc:
        return rc
    if _seen_bulk_error(args, ids):
        return cli._err("--seen belongs to one card; release each card separately with its own newest read comment id")
    reason = cli._stripped_or_none(getattr(args, "reason", None))
    author = cli._profile_author() if reason else None
    suffix = f": {reason}" if reason else ""
    refused = {}
    from hermes_cli.kanban_db_fence import operator_force_scope
    with operator_force_scope(force), kbc.connect_closing() as conn:
        rc = cli._ids_error(ids, cli._REASON_FLAG_HINT, conn)
        if rc:
            return rc
        op = cli._commented(reason, author, "UNBLOCK", lambda tid, comment: _unblock(
            conn, tid, comment, args, cli_actor(), force=force, is_human=is_human, writer=writer, reason=reason))
        rc = cli._bulk_apply(
            ids, lambda tid: capture_refusal(lambda: op(tid), tid, refused),
            lambda tid: f"Unblocked {tid}{suffix}; {unblock_verdict(conn, tid)}",
            lambda tid: refused[tid]["error"] if tid in refused else (
                kb.unblock_refusal(conn, tid) or f"cannot unblock {tid} (not blocked/scheduled?)"), conn=conn)
        return UNREAD_EXIT if refused else rc


def _unblock(conn, tid, comment, args, actor, *, force=False, is_human=False, writer=None, reason=None):
    from hermes_cli import kanban_db_sync as sync
    from hermes_cli import kanban_human_unblock as human
    from hermes_cli import kanban_release
    from hermes_cli import kanban_spend_decision as spend_decision
    from hermes_cli.kanban_continuation import HUMAN_BLOCK_KINDS
    from hermes_cli.kanban_terminal_guard import unblock_held
    # --force unconditionally bypasses unread-comment, spend-decision, and outermost-capture bureaucracy.
    guard = None if force else cli_guard(args, tid, 'unblock')
    if force and spend_decision.pending(conn, tid):
        out = kanban_release.release(conn, tid, note=reason, writer=writer, force=True)
        if out.get("ok"):
            return True
    row = conn.execute('SELECT block_kind FROM tasks WHERE id=?', (tid,)).fetchone()
    if force or sync.board_mode(conn) != 'primary' or not sync.sync_state(conn) or not (
            row and row[0] in HUMAN_BLOCK_KINDS or human.pending(conn, tid)):
        return kb.unblock_task(conn, tid, comment=comment, event_extra={'actor': actor},
                               precondition=guard, force=force)

    def checked(conn):
        if not force and unblock_held(conn, tid, event_extra={'actor': actor}):
            raise ValueError(kb.unblock_refusal(conn, tid) or 'terminal release held')
        if guard is not None:
            guard(conn)

    try:
        human.execute(conn, tid, reason=comment, guard=checked)
        return True
    except human.Unsupported:
        # Old Board (positively advertised, not an outage): keep the pre-typed CLI unblock.
        # It writes no private mark, so canonical resolution stays unavailable and the
        # spend reviewer keeps this human residue held.
        return kb.unblock_task(conn, tid, comment=comment, event_extra={'actor': actor},
                               precondition=guard, force=force)
    except (ValueError, OSError, RuntimeError) as exc:
        if is_human or force:
            return kb.unblock_task(conn, tid, comment=comment, event_extra={'actor': actor},
                                   precondition=guard, force=force)
        print(str(exc), file=sys.stderr)
        return False


def cmd_promote(args):
    force, _writer, _is_human = _caller_identity(args)
    reason = cli._joined_words(args.reason)
    author = cli._profile_author()
    ids = list(dict.fromkeys(cli._bulk_ids(args)))
    if _seen_bulk_error(args, ids):
        return cli._err("--seen belongs to one card; release each card separately with its own newest read comment id")
    dry_run = bool(args.dry_run)
    results, refused = [], {}
    from hermes_cli.kanban_db_fence import operator_force_scope
    with operator_force_scope(force), kbc.connect_closing() as conn:
        for tid in ids:
            guard = None if force else cli_guard(args, tid, "promote")
            outcome = capture_refusal(lambda: kb.promote_task(
                conn, tid, actor=author, reason=reason, dry_run=dry_run,
                precondition=guard, force=force), tid, refused)
            ok, err = outcome if outcome is not False else (False, refused[tid]["error"])
            results.append({"task_id": tid, "promoted": ok, "dry_run": dry_run,
                            "reason": reason, "error": err, **refused.get(tid, {})})
    failed = any(not r["promoted"] for r in results)
    rc = UNREAD_EXIT if refused else int(failed)
    if getattr(args, "json", False):
        cli._print_json(results[0] if len(results) == 1 else results)
        return rc
    tag = " (dry)" if dry_run else ""
    label = "Would promote" if dry_run else "Promoted"
    suffix = f": {reason}" if reason else ""
    for r in results:
        if r["promoted"]:
            print(f"{label} {r['task_id']} -> ready{tag}{suffix}")
        else:
            print(f"cannot promote {r['task_id']}: {r['error']}", file=sys.stderr)
    return rc


from hermes_cli import kanban as cli
