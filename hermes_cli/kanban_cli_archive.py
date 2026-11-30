"""``hermes kanban archive``: archive cards, purge archived ones, or (``--reason``) a human operator archive of a
contained card (:mod:`hermes_cli.kanban_containment_human`). Moved out of the ``kanban`` CLI facade. [daveey]"""
from __future__ import annotations

import argparse
from typing import Optional

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_foreign_card as _foreign_card
from hermes_cli.kanban_archive_scope import worker_archive_scope
from hermes_cli.kanban_output import _bulk_apply, _err


from hermes_cli.worker_drain_fence import fenced


@fenced("kanban.cli_archive_forward")
def _forward_hub_archive(tid: str, *, reason: Optional[str], board: Optional[str], yes: bool, force: bool) -> Optional[bool]:
    import re
    import shlex
    import subprocess
    if not re.fullmatch(r"t_[0-9a-f]{6,32}", tid):
        return None
    try:
        from hermes_cli import kanban_db_sync as sync
        cfg = sync.sync_config()
        if not cfg.get("enabled"):
            return None
    except (ImportError, OSError, ValueError, TypeError):
        return None
    parts = ["hermes", "kanban", "archive", shlex.quote(tid)]
    if board:
        parts.extend(["--board", shlex.quote(str(board))])
    if reason:
        parts.extend(["--reason", shlex.quote(str(reason))])
    if yes:
        parts.append("--yes")
    if force:
        parts.append("--force")
    try:
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "ubuntu@hermes-hub", " ".join(parts)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None


def cmd_archive(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_comment_writer import cli_comment_writer
    ids = list(args.task_ids or [])
    purge_ids = list(getattr(args, "purge_ids", None) or [])
    force = bool(getattr(args, "force", False))
    if ids and purge_ids:
        return _err("choose either task_ids to archive or --rm archived task_ids")
    if not ids and not purge_ids:
        return _err("at least one task_id is required")
    writer = ("human", None, "operator-force") if force else cli_comment_writer()
    is_human = force or writer[0] == "human"
    from hermes_cli.kanban_db_fence import operator_force_scope
    with operator_force_scope(force), kbc.connect_closing() as conn:
        if purge_ids:
            return _bulk_apply(purge_ids, lambda tid: kb.delete_archived_task(conn, tid), lambda tid: f"Deleted {tid}",
                               lambda tid: f"cannot delete {tid} (must already be archived)")
        vias: dict[str, Optional[str]] = {}
        forwarded: dict[str, bool] = {}
        for tid in ids:
            foreign = _foreign_card.refusal(conn, tid)  # [daveey] only a replica copy here: name the owner
            if foreign:
                if is_human and _forward_hub_archive(
                        tid, reason=getattr(args, "reason", None),
                        board=getattr(args, "board", None), yes=bool(getattr(args, "yes", False) or force),
                        force=force) is True:
                    forwarded[tid] = True
                    continue
                if not force:
                    return _err(f"cannot archive {tid}: {_foreign_card.REJECTION}: {foreign}")
            if not force:
                refusal, vias[tid] = worker_archive_scope(conn, tid)
                if refusal:
                    return _err(refusal)
            else:
                vias[tid] = "operator-force"
        if forwarded and len(forwarded) == len(ids):
            for tid in ids:
                print(f"Archived {tid}")
            return 0
        human = None
        from hermes_cli.kanban_containment_connections import held
        if getattr(args, "reason", None) is not None or (force and any(held(conn, tid) for tid in ids if tid not in forwarded)):  # [daveey] a human operator closes contained cards
            from hermes_cli.kanban_containment_human import HumanArchive, for_caller
            from hermes_cli.kanban_containment_lifecycle import ContainmentRefused
            loose = [tid for tid in ids if tid not in forwarded and not held(conn, tid)]
            if loose and not force:
                return _err(f"--reason (a human operator archive) applies only to a contained card; not contained: "
                            f"{', '.join(loose)}")
            reason_text = getattr(args, "reason", None) or "Operator archive (--force)"
            try:
                human = HumanArchive(reason_text.strip() or "Operator archive (--force)") if force else for_caller(args.reason)
            except ContainmentRefused as exc:
                return _err(f"cannot archive {', '.join(ids)}: {exc}")
            from hermes_cli.kanban_containment_human import dependents
            waiting = {tid: dependents(conn, tid) for tid in ids if tid not in forwarded and held(conn, tid)}
            for tid, deps in waiting.items():
                if deps:
                    print(f"{tid} has {len(deps)} dependent card(s) that will stay waiting, and cannot be unlinked "
                          "while its containment hold stands:")
                    for dep, status, title in deps:
                        print(f"  {dep}  {status:8s}  {title}")
            if any(waiting.values()) and not (getattr(args, "yes", False) or force):
                return _err("refusing the human operator archive without --yes: the dependent cards above stay "
                            "waiting on a parent that never succeeds; rerun with --yes to archive anyway")
        # A card another machine runs under its live Board lease gets a stop request, not a local status write
        # the Board would reject (kanban_remote_stop). [daveey]
        from hermes_cli.kanban_remote_stop import RemoteArchiveRefused, archive as _archive
        outcomes: dict[str, dict] = {}
        refusals: dict[str, str] = {}

        from hermes_cli.kanban_containment_lifecycle import ContainmentRefused as _Contained

        def _one(tid: str) -> bool:
            if forwarded.get(tid):
                outcomes[tid] = {"status": "archived"}
                return True
            try:
                kwargs = {"human": human} if (human and held(conn, tid)) else {}
                out = _archive(conn, tid, via=vias.get(tid), **kwargs)
            except RemoteArchiveRefused as exc:
                if force:
                    out = kb.archive_task(conn, tid, via=vias.get(tid), human=human if held(conn, tid) else None)
                    if out:
                        outcomes[tid] = {"status": "archived"}
                        return True
                refusals[tid] = str(exc)
                return False
            except _Contained as exc:  # [daveey] say why, and who can still archive it
                if force:
                    out = kb.archive_task(conn, tid, via=vias.get(tid), human=human or None)
                    if out:
                        outcomes[tid] = {"status": "archived"}
                        return True
                refusals[tid] = f"cannot archive {tid}: {exc}"
                return False
            if out:
                outcomes[tid] = out
            return bool(out)

        def _ok_line(tid: str) -> str:
            out = outcomes[tid]
            if out.get("status") == "archive_pending":
                return (f"Archive pending {tid}: running on {out['holder']} under its live lease; a stop request "
                        f"was sent and {out['holder']} archives it at its next dispatcher tick")
            return f"Archived {tid}"

        return _bulk_apply(ids, _one, _ok_line, lambda tid: refusals.get(tid) or f"cannot archive {tid}", conn=conn)
