"""Centralized resume-time guard for Kanban-owned sessions (#68779) — the ONE place that
decides whether a Kanban worker transcript may resume as an ordinary session.

A Kanban dispatcher worker transcript must never continue as a write-capable ordinary
CLI / Desktop / TUI session: the resumed process carries none of the dispatcher-granted
ownership env (``HERMES_KANBAN_TASK`` / ``HERMES_KANBAN_RUN_ID`` / ``HERMES_KANBAN_BOARD`` /
``HERMES_KANBAN_CLAIM_LOCK``), so the board cannot observe or supervise it — and unblocking
the card can then dispatch a second writer into the same workspace. Every surface that makes
a resumed session WRITE-CAPABLE asks this guard before loading history:

- interactive CLI ``--resume`` / ``-c`` (``HermesCLI._preload_resumed_session``),
- mid-chat ``/resume`` / ``/sessions <id>`` (``_handle_resume_command``),
- gateway ``session.resume`` — Desktop session history and the TUI picker
  (``tui_gateway/methods_session.py``).

Detection is persisted provenance (``sessions.is_kanban_owned``, or a store client's
``is_kanban_owned_session``: the session row's ``kanban`` source, checked across the compression
lineage a resume would materialize) plus
dispatch-time env for the exemption: a process that itself holds ``HERMES_KANBAN_TASK`` is a
dispatcher-owned run — the one legitimate supervised continuation — and may proceed.
"""

import contextlib
import logging
import os

logger = logging.getLogger(__name__)


def _dispatcher_owned_run() -> bool:
    """This process holds a dispatcher-granted Kanban task (``HERMES_KANBAN_TASK``, exactly
    what ``_default_spawn`` injects into worker children). That is the grant boundary: only a
    run the dispatcher owns — task, run id, claim, heartbeat — may continue a worker
    transcript, so it is exempt from the guard."""
    try:
        from gateway.session_context import get_session_env
    except ImportError:  # no gateway context (plain CLI child) — read the process env
        get_session_env = os.environ.get
    return bool(str(get_session_env("HERMES_KANBAN_TASK", "") or "").strip())


def kanban_resume_refusal(db, session_id: str, *, persistence=None):
    """Human-readable refusal reason when ``session_id`` is a Kanban-owned session that must
    NOT resume as an ordinary write-capable session, or ``None`` when the resume may proceed.

    With *persistence* the storage interface classifies and *db* is not read; otherwise *db*'s
    ``is_kanban_owned_session`` does. Fails open ONLY for a store that cannot classify at all (a
    probe error must never block an ordinary session); a POSITIVE kanban-provenance match always
    refuses. Read failures are logged, not surfaced to the user as success.
    """
    if not session_id:
        return None
    if _dispatcher_owned_run():
        return None
    probe = getattr(db, "is_kanban_owned_session", None) if persistence is None else None
    if persistence is None and probe is None:  # lightweight adaptor DB without the method — cannot classify
        return None
    try:
        owned = probe(session_id) if probe is not None else persistence.sessions.is_kanban_owned(session_id)
    except Exception:
        # Deliberate fail-open boundary: an ordinary session must never be blocked by a
        # broken probe, so classify as unknown and log the full traceback for diagnosis.
        logger.warning("kanban resume probe failed for %s (proceeding unclassified)",
                       session_id, exc_info=True)
        return None
    # Strict True: the store answers a real bool; anything else (a test double, an adaptor
    # quirk) is treated as unclassified, keeping the guard open for every non-worker store.
    if owned is not True:
        return None
    from agent.i18n import t
    return t("cli.resume.kanban_owned", session_id=session_id)


def _is_kanban_session_id(persistence, session_id: str) -> bool:
    with contextlib.suppress(Exception):
        return persistence.sessions.is_kanban_owned(session_id) is True
    return False


def _is_kanban_tip(persistence, tip_id: str, tip_row: dict | None) -> bool:
    if tip_id.startswith("card_sess_") or _is_kanban_session_id(persistence, tip_id):
        return True
    if not tip_row:
        return False
    meta = tip_row.get("metadata")
    return tip_row.get("source") == "kanban" or (
        isinstance(meta, dict) and meta.get("session_role") == "card_working_session"
    )


def resume_redirect_refusal_reason(
    persistence, target_id: str, found_row: dict, tip_id: str, tip_row: dict | None,
) -> str | None:
    """Return a refusal reason if following ``target_id -> tip_id`` crosses a kanban or visibility boundary."""
    if not _is_kanban_session_id(persistence, target_id) and _is_kanban_tip(persistence, tip_id, tip_row):
        return "target is kanban-owned while requested session is not"
    if not bool(found_row.get("hidden")) and tip_row is not None and bool(tip_row.get("hidden")):
        return "target is hidden while requested session is visible"
    return None


def apply_guarded_resume_tip(
    persistence, target_id: str, found_row: dict, tip_id: str, row_of, log=logger,
) -> tuple[str, dict]:
    """Resolve *tip_id* and apply the redirect unless it crosses a kanban or visibility boundary."""
    tip_row = None
    with contextlib.suppress(Exception):
        tip_row = row_of(persistence.sessions.get(tip_id))
    if (reason := resume_redirect_refusal_reason(persistence, target_id, found_row, tip_id, tip_row)) is not None:
        log.warning("Refusing resume redirect %s -> %s: %s; keeping original session", target_id, tip_id, reason)
        return target_id, found_row
    return tip_id, tip_row or found_row
