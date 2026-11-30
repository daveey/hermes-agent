"""Interactive session_events sideband delivery for Kanban notifications."""

from __future__ import annotations

import contextlib
import logging
from typing import Any

logger = logging.getLogger(__name__)


def deliver_interactive_sideband(
    sid: str,
    session: dict,
    batch: list,
    diagnostic: bool,
    *,
    session_db_fn,
    submit_row_target_key_fn,
    text_keys_fn,
    emit_fn,
    ack_durable_fn,
    mark_delivered_fn,
    release_turn_fn,
    rewind_refused_fn,
) -> bool:
    """Route interactive-session Kanban notices to ``session_events`` instead of ``role='user'``."""
    from hermes_state_errors import CompressionSessionClosedError, KanbanNoticeOverlapError, SessionTurnLeaseLostError

    try:
        with session_db_fn(session) as db:
            if db is None or not hasattr(db, "append_session_event"):
                return False
            target = submit_row_target_key_fn(session)
            if not target or not getattr(db, "should_route_notice_to_sideband", lambda _id: False)(target):
                return False
            from tui_gateway.kanban_claim_custody import batch_text, fresh_texts
            from tui_gateway.kanban_remote_late import missing_texts

            keys = text_keys_fn(batch)
            done = db.kanban_notice_keys_delivered(target, keys) if keys else set()
            fresh = fresh_texts(missing_texts(batch, done), done) if keys else batch
            if fresh:
                text = batch_text(fresh)
                meta: dict[str, Any] = {"display_text": text}
                if keys:
                    meta["kanban_event_keys"] = [k for k in keys if k not in done]
                if diagnostic:
                    meta["notification_category"] = "diagnostic"
                event_id = db.append_session_event(target, "kanban_notice", text, meta)
                with contextlib.suppress(OSError, RuntimeError, ValueError, TypeError):
                    emit_fn("session.event", sid, {
                        "id": event_id,
                        "event_kind": "kanban_notice",
                        "content": text,
                        "metadata": meta,
                    })
    except (SessionTurnLeaseLostError, CompressionSessionClosedError):
        with session["history_lock"]:
            session["_kanban_pending"] = batch + (session.get("_kanban_pending") or [])
        release_turn_fn(session)
        return True
    except KanbanNoticeOverlapError:
        release_turn_fn(session)
        rewind_refused_fn(session, batch, not_owned=False)
        return True
    except (OSError, RuntimeError, ValueError, TypeError):
        logger.debug("kanban sideband route fell back for %s", sid, exc_info=True)
        return False
    ack_durable_fn(session, {id(t) for t in batch})
    mark_delivered_fn(session, batch)
    release_turn_fn(session)
    return True
