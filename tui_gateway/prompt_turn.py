"""The prompt turn: ``_run_prompt_submit`` and the per-phase helpers it drives.

Bodies are rebound onto server.py's globals at install time (method_ctx.bind_module),
so they reference server.py globals bare.  Turn shape (one fresh daemon thread):
admit -> crash marker -> bind scopes -> resolve message -> run_conversation ->
commit history / message.complete -> goal & loop hooks -> release scopes ->
post-turn follow-ups (queued prompt, goal continuation, notifications).
"""

from __future__ import annotations

import dataclasses

from .exit_job_receipts import USER_STOP_AT_EXIT
from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()


def _bot_mode_delivery_text(response: Any, *, successful: bool) -> Any:
    """Return the text Bot Mode may render or relay after a completed turn.

    The gateway owns the canonical marker set.  Keep the row and completion
    event intact, but make a successful bare marker invisible at every Bot
    Mode delivery boundary.  Failed turns intentionally fail open so their
    diagnostic text is never swallowed.
    """
    from gateway.response_filters import is_intentional_silence_response, strip_trailing_silence_marker
    if not successful:
        return response
    return "" if is_intentional_silence_response(response) else strip_trailing_silence_marker(response)


def _is_bot_mode_session(session: dict) -> bool:
    """Whether this completion belongs to the canonical Bot Chat surface.

    Same resolution as the system-prompt gate: the agent's title hint first (the DB
    title lands after turn 1 and ``pending_title`` is cleared once it does), then the
    live title from the session store.
    """
    from tools.bot_mode_probe import BOT_CHAT_TITLE
    hint = str(getattr(session.get("agent"), "_session_title_hint", "") or "").strip()
    if hint:  # any explicit hint decides; only an empty one costs a session-store read
        return hint == BOT_CHAT_TITLE
    return _session_live_title(session, _session_lookup_key(session)) == BOT_CHAT_TITLE


def _hook_failure(what: str, exc: BaseException) -> None:
    print(f"[tui_gateway] {what} failed: {type(exc).__name__}: {exc}", file=sys.stderr)


def _is_successful_goal_turn(result: Any, status: str, raw: Any) -> bool:
    """Whether a turn produced a real response the goal judge can use.

    A non-failed ``max_iterations_reached(...)`` handoff is a resumable turn boundary, not a
    failure: its summary must reach the judge so an active goal continues (#102213). Failed,
    interrupted and other ``completed is False`` turns still stay out (cf. #63180)."""
    from agent.turn_failure_copy import is_max_iteration_handoff
    if status != "complete" or not isinstance(raw, str) or not raw.strip():
        return False
    if not isinstance(result, dict):
        return True
    if result.get("failed") or result.get("interrupted"):
        return False
    return result.get("completed") is not False or is_max_iteration_handoff(result)


def _active_goal_manager(session: dict):
    """The session's GoalManager when a goal is active, else None."""
    from hermes_cli.goals import GoalManager
    try:
        max_turns = int((_load_cfg().get("goals") or {}).get("max_turns", 20) or 20)
    except Exception:
        max_turns = 20
    goal_mgr = GoalManager(
        session_id=str(session.get("session_key") or ""), default_max_turns=max_turns)
    return goal_mgr if goal_mgr.is_active() else None


def _plan_goal_compression_recovery(
    session: dict, result: Any, *, status: str, raw: Any) -> tuple[str | None, str | None]:
    """Bounded active-goal retry after compression exhaustion: ``(continuation, notice)``.
    Exhaustion is a failed turn (never judge input, never a spent goal turn); one fresh
    continuation is allowed, a second exhaustion pauses the goal instead of spinning."""
    if not (isinstance(result, dict) and result.get("compression_exhausted")):
        if _is_successful_goal_turn(result, status, raw):
            session.pop(_GOAL_COMPRESSION_RECOVERY_ATTEMPTS, None)
        return None, None
    if not str(session.get("session_key") or ""):
        return None, None
    if (goal_mgr := _active_goal_manager(session)) is None:
        session.pop(_GOAL_COMPRESSION_RECOVERY_ATTEMPTS, None)
        return None, None
    goal_created_at = float(getattr(goal_mgr.state, "created_at", 0.0) or 0.0)
    goal_text = getattr(goal_mgr.state, "goal", "")
    recovery_state = session.get(_GOAL_COMPRESSION_RECOVERY_ATTEMPTS)
    attempts = 0
    if (
        isinstance(recovery_state, dict)
        and recovery_state.get("goal_created_at") == goal_created_at
        and recovery_state.get("goal") == goal_text):
        with contextlib.suppress(TypeError, ValueError):
            attempts = int(recovery_state.get("attempts", 0) or 0)
    continuation_prompt = goal_mgr.next_continuation_prompt()
    if attempts < _GOAL_COMPRESSION_RECOVERY_LIMIT and continuation_prompt:
        session[_GOAL_COMPRESSION_RECOVERY_ATTEMPTS] = {
            "goal_created_at": goal_created_at, "goal": goal_text, "attempts": attempts + 1}
        return (
            continuation_prompt,
            "Context compression was exhausted. Retrying the active goal once.")
    goal_mgr.pause(reason="context compression exhausted twice consecutively")
    # A later explicit /goal resume gets a fresh bounded recovery cycle.
    session.pop(_GOAL_COMPRESSION_RECOVERY_ATTEMPTS, None)
    return None, (
        "Goal paused after context compression was exhausted twice. "
        "Run /compress, then /goal resume to continue.")


def _retain_unadmitted_submit_row(history: list, staged: Any) -> bool:
    """Keep the accepted row address for takeover's existing reload/rewind path.

    No new send or queue: the row already exists in SQLite. Losing it from warm history
    makes a retry append a second user turn instead of rewinding this exact send.
    """
    if not isinstance(staged, dict) or _message_row_id(staged) is None:
        return False
    if any(_message_row_id(message) == _message_row_id(staged) for message in history):
        return False
    history.append(staged)
    return True


def _admit_prompt_turn(
    sid: str, session: dict, text: Any, image_paths: list[str] | None,
    queued_prompt_generation: int | None, display_kind: str | None,
    display_metadata: dict | None, *, report_ownership_refusal: bool = True) -> tuple[list[str], Any] | None:
    """Ownership + liveness gate every turn source must cross; ``(images, agent)`` or None.
    Synthesized turns (auto-continue, wake-ups) call ``_run_prompt_submit`` directly — the
    bypass that once let a second backend run a duplicate turn."""
    from tui_gateway.gateway_background_holder import automatic_owner_wait
    from tui_gateway.turn_admission import live_turn_holds, mark_live_turn, note_refusal, owns
    note_refusal(spared_live_turn=False)
    with session["history_lock"]:
        if not owns(session):
            return None
    held_lease = session.get("active_session_lease")
    # When the session already holds its lease this is a cheap dict check. See #94778.
    # [daveey] A chat handed over to another gateway (hermes sessions move) is fenced here, before the slot claim.
    if not session.get("_closing") and (ownership_refusal := (
            _session_moved_refusal(session) or _ensure_active_session_slot(sid, session))) is not None:
        logger.info(
            "Refusing turn for session %s at _run_prompt_submit: %s",
            session.get("session_key") or sid,
            getattr(ownership_refusal, "reason", None) or "refused")
        with session["history_lock"]:
            if not owns(session):
                return None
            # [daveey] A submit refused while an admitted turn runs on this record owns none of that turn's
            # state: its running, admission ref, in-flight turn and marker stay the live turn's (2026-11-20).
            # Defensive: every current caller claims ``running`` first (turn_admission.LIVE_TURN).
            spared = live_turn_holds(session)
            if not spared:
                session["running"] = False
                staged = session.pop("_submit_user_row", None)
                if _retain_unadmitted_submit_row(session["history"], staged):
                    session["history_version"] = int(session.get("history_version", 0)) + 1
        reason = getattr(ownership_refusal, "reason", None) or "SESSION_COORDINATION_UNAVAILABLE"
        # [daveey] Read by the notification poller (_notif_after_submit): a synthesized turn refused for
        # ownership backs off instead of re-running every poll (139 refusal cards in 110 s, 2026-10-28).
        session["_turn_owner_refusal"] = reason
        session["_turn_owner_refusal_ledger_status"] = getattr(ownership_refusal, "ledger_status", None)
        note_refusal(spared_live_turn=spared)
        if spared:
            logger.info("Refused submit for session %s left the live turn's state alone",
                        session.get("session_key") or sid)
        elif (wait_reason := automatic_owner_wait(session, ownership_refusal, foreign_owner=_foreign_turn_owner)):
            logger.info("automatic turn for %s deferred: %s", session.get("session_key") or sid, wait_reason)
        elif _transient_ownership_refusal(ownership_refusal):
            logger.info("turn for %s deferred: ownership coordination pending (%s, pid=%s)",
                        session.get("session_key") or sid, ownership_refusal.ownership_cause,
                        getattr(ownership_refusal, "holder_pid", 0))
            if not session.get("_synthesized_turn"):
                with session["history_lock"]:
                    _clear_inflight_turn(session)
                _emit("message.complete", sid, {
                    "text": "Hermes is updating or checking this chat's owner. This message has not run; please send it again when the update finishes.",
                    "status": "complete", "usage": {}})
        elif report_ownership_refusal:
            # [daveey] retire_marker=False: this submit wrote no marker; the one on disk is a live turn's.
            _emit_terminal_turn_error(
                sid, session, ownership_refusal,
                error_surface={"layer": "gateway", "code": reason, "retryable": False}, retire_marker=False)
        return None
    with session["history_lock"]:
        if not owns(session):
            return None
        # This process owns the chat again: any notification refusal backoff is over. [daveey]
        for key in ("_turn_owner_refusal", "_turn_owner_refusal_ledger_status",
                    "_notif_owner_refused_until", "_notif_owner_refusal_delay"):
            session.pop(key, None)
        if session.get("_closing") or (
            queued_prompt_generation is not None
            and int(session.get("_queued_prompt_generation", 0)) != queued_prompt_generation):
            session["running"] = False
            session.pop("_submit_user_row", None)
            if session.get("_closing") and session.get("active_session_lease") is not held_lease:
                # Close stops waiting for this thread after a grace and then finalizes. A lease this
                # admission claimed after that finalize has no other code path that releases it; one
                # the session already held stays for close's own handoff (_settle_isolated_turn_before_close).
                _release_active_session_slot(session)
            return None
        if not admit_synthesized_turn(session):
            # [daveey] A backend exit fenced automatic turns after this one's claim: its notice is journaled
            # for the next backend (exit_job_receipts), so it must not also run here. Delivery itself is
            # committed only at the start below (start_synthesized_turn).
            session["running"] = False
            return None
        images = list(session.get("attached_images", []) if image_paths is None else image_paths)
        if image_paths is None:
            session["attached_images"] = []
        inflight = session.get("inflight_turn")
        # A retained failed turn (see _fail_inflight_turn) is a stale leftover
        # by the time a new turn starts — replace it, never append onto it.
        if not isinstance(inflight, dict) or inflight.get("status") == "error":
            _start_inflight_turn(
                session, text, display_kind=display_kind, display_metadata=display_metadata)
        agent = session["agent"]
        if agent is None:
            session["running"] = False
        else:
            mark_live_turn(session)
            with contextlib.suppress(Exception):
                agent.clear_interrupt()
    if agent is None:
        # A deferred build can finish without attaching an agent (its record was replaced or closed
        # mid-build: ``agent_ready`` set, ``agent`` None, see ``_start_agent_build``).  Every turn source
        # crosses this gate, so refuse here with a retryable frame: the turn body used to dereference the
        # missing agent twice (in ``_invoke_agent`` and again in its ``finally``), which killed the turn
        # thread with ``running`` still True — the prompt vanished and the session stayed "busy" (#111531).
        reason = session.get("agent_error") or AGENT_MISSING_FOR_TURN
        logger.info("Refusing turn for session %s: no agent attached (%s)", session.get("session_key") or sid, reason)
        # [daveey] retire_marker=False: refused before its body ran, this turn wrote no marker; one on disk is
        # another turn's (a sibling record's live turn, or a marker a resume will continue).
        _emit_terminal_turn_error(
            sid, session, reason,
            error_surface={"layer": "runtime", "code": "agent_init_failed", "retryable": True}, retire_marker=False)
        return None
    return images, agent


def _carry_paused_marker(session: dict, home, marker_key: str) -> bool:
    """[daveey] A synthesized turn (process completion, kanban notice, wake-up) landing on a turn paused for
    a core update runs without a marker of its own: writing one would overwrite the paused request and its
    retirement would drop it, so the paused turn never continued. Only a typed message retires the pause."""
    from tui_gateway.turn_marker import read_turn_marker
    from tui_gateway.update_pause import PAUSE_REASON
    marker = read_turn_marker(home, marker_key) if marker_key else None
    if not marker or marker.get("reason") != PAUSE_REASON:
        return False
    with session["history_lock"]:
        session["_paused_marker_carried"] = marker_key
    logger.info("core-update pause: synthesized turn on %s keeps the paused turn's marker", marker_key)
    return True


def _rearm_carried_pause_watcher(sid: str, session: dict, st) -> None:
    """[daveey] A synthesized turn that ran over a core-update-paused marker re-arms the in-place watcher however
    it ended (complete, raised, refused at prepare): otherwise, on a backend that already restarted, nothing
    continues the paused turn. ``_paused_marker_carried`` stays set until the next turn records its own marker,
    so later retire paths (the backstop above, an idle Stop) keep the paused request too."""
    if st.marker_key:  # this turn wrote a marker of its own, so it did not carry the pause
        return
    with session["history_lock"]:
        carried = str(session.get("_paused_marker_carried") or "")
    if not carried:
        return
    try:
        from tui_gateway import update_pause
        update_pause.start_in_place_watcher(sid, session, carried)
    except Exception:  # health: allow BLE001 -- a failed re-arm must not mask the turn's own outcome; logged
        logger.exception("core-update pause: could not re-arm the watcher for %s", carried)


def _record_turn_marker(session: dict, text: Any, *, auto_continue: bool = True,
                        notification_category: str | None = None) -> str:
    """Write the durable crash marker; returns the session key it was written under (compression
    can rotate session_key mid-turn).  A surviving marker means the process died mid-turn.
    The key is published before the disk write so an interrupt racing startup can retire
    it; the post-write cancel check closes the inverse race (Stop landed first, no file)."""
    session["_first_request_prompt_secured"] = False
    marker_home = _session_home(session)
    marker_key = str(session.get("session_key") or "")
    marker_attempt = int(session.pop("_auto_continue_attempt", 0) or 0)
    marker_pauses = int(session.pop("_auto_continue_pauses", 0) or 0)
    retry_not_before = session.pop("_auto_continue_provider_retry_not_before", None)  # a continuation's wait only
    killed_jobs = session.pop("_auto_continue_killed_jobs", None)
    marker_text = session.pop("_auto_continue_prompt", None) or text
    session.pop("_refused_turn_marker_key", None)
    session.pop("_turn_concluding_marker_key", None)  # [daveey] a new turn: its marker is live again
    refused_prompt = session.pop("_refused_turn_prompt", None)
    session.pop("_refused_turn_earlier", None)
    if refused_prompt and not marker_attempt:  # a new message overtook the replay: if it is refused too, it carries it
        session["_refused_turn_earlier"] = refused_prompt
    session.pop("_paused_marker_carried", None)
    synthesized = session.pop("_synthesized_turn", False)
    until_tool = bool(session.pop("_marker_until_tool", False))
    # [daveey] A core-update pause kept the previous turn's marker; this turn owns (and retires) its own.
    session.pop("_update_pause_marker_key", None)
    # A carried turn that raised before pause_stands left this in-memory flag. Its on-disk carried_turn_paused stamp
    # is kept on purpose: the hook paid the pause and the notification turn then raised, so it did not finish and
    # the continuation should name it (CARRIED_TURN_NOTE). Only a turn that ran on (job stop failed) or that the user
    # stopped takes the stamp back (update_pause.boundary_pause_hook / pause_stands).
    session.pop("_carried_pause_stamped", None)
    if not synthesized:  # the continuation (or a typed message) started: automatic turns may run again
        session.pop("_update_pause_due_until", None)
    if synthesized and not marker_attempt and _carry_paused_marker(session, marker_home, marker_key):
        return ""
    if isinstance(marker_text, str) and marker_text.strip():
        with session["history_lock"]:
            session["_active_turn_marker_key"] = marker_key
            # [daveey] _on_tool_start switches an at-most-once turn's marker off before its first tool runs.
            session["_until_tool_marker_key"] = marker_key if until_tool and auto_continue else ""
            from tui_gateway.session_notifications import COMPLETION_UNSECURED
            carried = list(session.get(COMPLETION_UNSECURED) or ())
        recorded = record_turn_start(marker_home, marker_key, marker_text, attempts=marker_attempt,
                          carried_job_ids=carried,
                          auto_continue=auto_continue,
                          **({"until_tool": True} if until_tool and auto_continue else {}),
                          **({"killed_jobs": killed_jobs} if killed_jobs else {}),
                          **({"pauses": marker_pauses} if marker_pauses else {}),
                          **({"provider_retry_not_before": retry_not_before} if retry_not_before else {}),
                          **({"notification_category": "diagnostic"}
                             if notification_category == "diagnostic" else {}))
        with session["history_lock"]:
            # [daveey] The backend exit's own interrupt is not a Stop: like _retire_turn_marker, keep the marker
            # it raced (only a user Stop before the exit drops it). That marker's prompt now carries any notice
            # this turn was started with, so the exit journal stops reporting those separately.
            exit_keeps = session.get("_exit_keeps_turn_marker") and not session.get(USER_STOP_AT_EXIT)
            marker_cancelled = bool(session.get("_turn_cancel_requested")) and not exit_keeps
            session["_first_request_prompt_secured"] = bool(recorded and not marker_cancelled)
            if recorded:  # only verified persistence secures the carried notices; a failed write keeps custody
                unsecured = session.get(COMPLETION_UNSECURED) or {}
                for pid in carried:
                    unsecured.pop(pid, None)
                if not unsecured:
                    session.pop(COMPLETION_UNSECURED, None)
        if marker_cancelled:
            from tui_gateway.turn_marker import retire_cancelled_turn_marker
            retire_cancelled_turn_marker(marker_home, marker_key)
    return marker_key


@dataclasses.dataclass(slots=True)
class _TurnScopes:
    """Reset tokens for the thread/context scopes a turn binds (filled incrementally)."""

    approval: Any = None
    session_tokens: list = dataclasses.field(default_factory=list)
    # The turn's profile state (home, secrets, terminal policy, runtime scope) as ONE bind; released
    # whole after post-turn housekeeping, which still runs under the session's own profile.
    profile: Any = None


def _route_turn_images(agent, prompt: Any, images: list[str]) -> Any:
    """Run message for a turn with attached images: "native" content parts, or "text" path
    references the agent analyzes in-loop (never blocking submit on vision calls).
    Decision table: agent/image_routing.py."""
    try:
        from agent.image_routing import build_native_content_parts, decide_image_input_mode
        from hermes_cli.config import load_config as _tui_load_config
        _provider, _model = _active_image_routing_identity(agent)
        mode = decide_image_input_mode(
            _provider, _model, _tui_load_config(),
            requested_provider=getattr(agent, "requested_provider", ""))
        if getattr(agent, "api_mode", "") == "codex_app_server":
            mode = "text"
    except Exception as _img_exc:
        print(f"[tui_gateway] image_routing decision failed, defaulting to text: {_img_exc}",
              file=sys.stderr)
        mode = "text"
    if mode != "native":
        return _build_image_ref_message(prompt, images)
    try:
        parts, skipped = build_native_content_parts(prompt, images)
        if skipped:
            print(
                f"[tui_gateway] native image attachment skipped {len(skipped)} unreadable path(s)",
                file=sys.stderr)
        if any(p.get("type") == "image_url" for p in parts):
            return parts
    except Exception as _img_exc:
        print(f"[tui_gateway] native attach failed, falling back to text: {_img_exc}",
              file=sys.stderr)
    return _build_image_ref_message(prompt, images)


def _start_turn_voice() -> tuple[Any, bool]:
    """Arm voice-mode turn audio; ``(tts_queue, thinking_started)``.  ``_tts_stream_begin``
    goes first: cutting a still-speaking previous turn IS this turn's barge-in, so it must
    latch before the caller consumes the latch."""
    tts_queue = _tts_stream_begin()
    if not _voice_mode_enabled():
        return tts_queue, False
    if _voice_cfg_dict().get("barge_in", True):
        _arm_full_duplex_listener()
    try:
        from tools.voice_mode import is_audio_output_active, start_thinking_sound

        def _thinking_should_play() -> bool:
            if is_audio_output_active():
                return False
            try:
                from hermes_cli.voice import is_continuous_active
                return not is_continuous_active()
            except Exception:
                return True
        return tts_queue, start_thinking_sound(should_play=_thinking_should_play)
    except Exception:
        return tts_queue, False


def _commit_turn_history(
    session: dict, result: dict, history: list, history_version: int) -> str | None:
    """Write the agent's messages back to session history; returns a client warning or None.
    If history_version moved mid-turn, the only tolerated mutation is a gateway-inserted
    pivot marker (compare content, not indices: ``_append_model_switch_marker`` strips prior
    markers in place); any other desync is surfaced, never dropped."""
    with session["history_lock"]:
        current_version = int(session.get("history_version", 0))
        if current_version == history_version:
            session["history"] = result["messages"]
            session["history_version"] = history_version + 1
            return None
        # History mutated externally during the turn. Check if the only mutation was a pivot marker the
        # gateway itself inserted mid-turn (#76870). If so the agent output is still valid — merge it into
        # the current history that now contains the marker. A personality change counts here too: unlike a
        # model switch it has no pending queue, so `/personality` during a running turn lands immediately
        # and used to read as a genuine desync, dropping the finished turn (#82756).
        # _append_model_switch_marker strips prior markers in-place then appends a new one, so the delta is
        # NOT a simple tail-slice — we must compare content, not indices.
        current_history = list(session["history"])
        history_no_markers = [e for e in history if not _is_pivot_marker(e)]
        current_no_markers = [e for e in current_history if not _is_pivot_marker(e)]
        if current_no_markers == history_no_markers and any(
                _is_pivot_marker(e) for e in current_history):
            # Auto-compression can leave the result shorter than the turn-start history.
            msgs = result["messages"]
            new_messages = msgs[len(history):] if len(msgs) > len(history) else list(msgs)
            session["history"] = current_history + new_messages
            session["history_version"] = current_version + 1
            return None
        print(
            f"[tui_gateway] prompt.submit: history_version mismatch "
            f"(expected={history_version} current={current_version}) — "
            f"agent output NOT written to session history",
            file=sys.stderr)
        return (
            "History changed during this turn — the response above is visible "
            "but was not saved to session history.")


def _result_status(result: dict) -> str:
    return (
        "interrupted" if result.get("interrupted")
        else "error" if result.get("error") else "complete")


# [daveey] System interrupts that must reach the user as a visible, retryable failure rather than a
# silent "cancelled" turn: issuer slug (agent.interrupt_control.interrupt_issuer) -> failure_reason.
_SURFACED_SYSTEM_INTERRUPTS = {"session_turn_lease_lost": "session_turn_lease_lost"}


def _surface_system_interrupt(result: Any) -> None:
    """Turn a lease-lost interrupt, or a forced core update's stop (``update_pause.FORCED_STOP_REASON``), into a
    failed result, in place. Desktop renders an
    ``interrupted`` turn with no text as nothing at all, so the user saw the agent simply stop. As a
    failure, the turn gets the error card in the transcript, a retained inflight snapshot for
    resume, and the row's error state. Text already produced is kept as a partial."""
    if not isinstance(result, dict) or not result.get("interrupted") or result.get("error"):
        return
    from tui_gateway.update_pause import FORCED_STOP_MESSAGE, FORCED_STOP_REASON
    if result.get("paused_for_update") == FORCED_STOP_REASON:
        # [daveey] A forced core update ended a turn that does not continue: it must not look like nothing.
        reason, message = FORCED_STOP_REASON, FORCED_STOP_MESSAGE
    else:
        reason = _SURFACED_SYSTEM_INTERRUPTS.get(str(result.get("interrupt_issuer") or ""))
        message = str(result.get("interrupt_message") or "Session turn lease lost.")
    if reason is None:
        return
    result["interrupted"] = False
    result["failed"] = True
    result["error"] = message
    result["failure_reason"] = reason
    result["failure_retryable"] = True
    final_text = result.get("final_response")
    if isinstance(final_text, str) and final_text.strip():
        result["partial"] = True


def _turn_outcome(result: Any, error_surface: dict | None = None) -> tuple[Any, str, str | None]:
    """Reduce a run_conversation result to ``(raw_text, status, last_reasoning)``."""
    if not isinstance(result, dict):
        return str(result), "complete", None
    raw = result.get("final_response", "")
    status = _result_status(result)
    # No visible response AND a real error: the assistant slot carries a plain account of the
    # failure (title from ``error_surface``, raw provider detail on a ``Details:`` line, next
    # step) rather than the bare provider body.  An empty successful turn still renders as empty.
    if (not raw) and result.get("error") and (result.get("failed") or result.get("partial")):
        raw = turn_error_text(result.get("error"), error_surface)
    # "Operation interrupted: waiting for model response (…)" is cancellation
    # metadata, not assistant prose (gateway/run.py and ACP suppress it too).
    # "Operation interrupted: waiting for model response (…)" is cancellation metadata, not assistant prose.
    # gateway/run.py and the ACP adapter already suppress this sentinel; without this the desktop paints it
    # as the agent's reply whenever a stop/steer lands mid-request (#7921).
    if status == "interrupted" and isinstance(raw, str) and raw.strip().startswith(
            INTERRUPT_WAITING_FOR_MODEL_PREFIX):
        raw = ""
    lr = result.get("last_reasoning")
    last_reasoning = lr.strip() if isinstance(lr, str) and lr.strip() else None
    return raw, status, last_reasoning


def _goal_followup_after_turn(
    sid: str, session: dict, result: Any, status: str, raw: Any) -> str | None:
    """/goal continuation (mirrors gateway/run._post_turn_goal_continuation): the prompt to
    chain once ``running`` is released, or None.  Compression failures are never judge
    input: the error text is not work toward the goal, and judging it spends a turn."""
    goal_followup = None
    compression_exhausted = bool(isinstance(result, dict) and result.get("compression_exhausted"))
    try:
        recovery_prompt, recovery_notice = _plan_goal_compression_recovery(
            session, result, status=status, raw=raw)
        if recovery_notice:
            from gateway.warning_notifications import render_notification
            render_notification(
                lambda: _emit("status.update", sid, {"kind": "goal", "text": recovery_notice}),
                platform="tui", user_config=getattr(session.get("agent"), "_notification_config", None))
        goal_followup = recovery_prompt or None
    except Exception as _goal_recovery_exc:
        _hook_failure("goal compression recovery", _goal_recovery_exc)
    if compression_exhausted or not _is_successful_goal_turn(result, status, raw):
        return goal_followup
    try:
        if session.get("session_key") and (goal_mgr := _active_goal_manager(session)) is not None:
            _active_deleg = 0
            try:
                from hermes_cli.goals import count_active_delegations, gather_background_processes as _gather_bg
                # Only THIS session's processes (TUI turns register under session_key): subagents'
                # pollers must not park the parent's goal. Same rule as the CLI and gateway loops.
                _bg_procs = _gather_bg(owner_task_id=session.get("session_key") or None)
                _active_deleg = count_active_delegations(getattr(session.get("agent"), "session_id", None))
            except Exception:
                _bg_procs = None
            decision = goal_mgr.evaluate_after_turn(
                raw, user_initiated=True, background_processes=_bg_procs, active_delegations=_active_deleg)
            if verdict_msg := decision.get("message") or "":
                _emit("status.update", sid, {"kind": "goal", "text": verdict_msg})
            if decision.get("should_continue") and (
                cont_prompt := decision.get("continuation_prompt") or ""):
                goal_followup = cont_prompt
    except Exception as _goal_exc:
        _hook_failure("goal continuation hook", _goal_exc)
    return goal_followup


def _after_complete_turn(sid: str, session: dict, st: _TurnRun, raw: Any) -> None:
    """Hooks for a ``complete`` turn: /loop tick evaluation, pending title, voice fallback."""
    try:
        from hermes_cli.loops import LoopManager
        loop_sid_key = session.get("session_key") or ""
        if loop_sid_key:
            loop_mgr = LoopManager(session_id=loop_sid_key)
            loop_state = loop_mgr.state
            if loop_state is not None and loop_state.awaiting_response:
                loop_decision = loop_mgr.complete_tick(raw if isinstance(raw, str) else "")
                if loop_msg := loop_decision.get("message") or "":
                    _emit("status.update", sid, {"kind": "loop", "text": loop_msg})
    except Exception as _loop_exc:
        _hook_failure("loop completion hook", _loop_exc)
    # Apply pending_title now that the DB row exists — in the session-owned profile store.
    if _pending := session.get("pending_title"):
        _session_key = session.get("session_key") or sid
        try:
            with _session_db(session) as _pdb:
                if _pdb and _pdb.set_session_title(_session_key, _pending):
                    session["pending_title"] = None
        except ValueError as exc:
            # Invalid/duplicate title — non-retryable, drop it; auto-title takes over.
            session["pending_title"] = None
            logger.info("Dropping pending title for session %s: %s", _session_key, exc)
        except Exception:
            pass  # transient DB failure — keep pending_title for retry
    # Voice fallback when the streaming pipeline couldn't start (tts_queue already spoke
    # everything otherwise); barge-aware.
    if st.tts_queue is None and isinstance(raw, str) and raw.strip() and _voice_tts_enabled():
        try:
            from agent.memory_provider import spawn_context_thread
            spawn_context_thread(_speak_text_with_barge, name="voice-tts-fallback", args=(raw,)).start()
        except ImportError:
            logger.warning("voice TTS skipped: hermes_cli.voice unavailable")
        except Exception as e:
            logger.warning("voice TTS dispatch failed: %s", e)


def _dispatch_followup_turn(rid, sid: str, session: dict, prompt: Any, what: str, *,
                            on_done=None, on_error=None) -> None:
    # This is an explicitly claimed NEW continuation, unlike an old build waiter
    # entering _run_prompt_submit. Adopt its generation before nested dispatch.
    from tui_gateway.turn_admission import stage
    with stage(session):
        _dispatch_claimed_followup(rid, sid, session, prompt, what, on_done=on_done, on_error=on_error)


def _dispatch_claimed_followup(rid, sid, session, prompt, what, *, on_done=None, on_error=None):
    """Chain one follow-up turn (caller set ``running``); on failure run ``on_error``, log,
    release ``running`` while it is still the caller's claim (``_notif_release_claim``)."""
    claim = session.get("_notif_turn_claim")
    try:
        _emit("message.start", sid)
        _run_prompt_submit(rid, sid, session, prompt)
        if on_done is not None:
            on_done()
    except Exception as exc:
        if on_error is not None:
            on_error()
        logger.exception("Follow-up turn dispatch failed: %s", what)
        _hook_failure(what, exc)
        _notif_release_claim(session, claim)


def _goal_waits_for_paused_turn(session: dict) -> bool:
    """[daveey] A /goal continuation must not run ahead of a turn paused for a core update. It claims the session
    directly (not through ``_notif_claim_turn``) and is a real turn, so it would record its own marker over the
    paused one and retire it: the paused request was replaced, not continued. Skip the tick instead; the paused
    turn's continuation (or the user's next message) ends with its own goal evaluation."""
    with session["history_lock"]:
        pending = bool(session.get("_paused_marker_carried") or session.get("_update_pause_marker_key"))
    if not pending:
        from tui_gateway.update_pause import continuation_due
        pending = continuation_due(session)
    if pending:
        logger.info("core-update pause: goal continuation for %s waits for the paused turn",
                    session.get("session_key") or "")
    return pending


def _run_post_turn_followups(
    rid, sid: str, session: dict, result: Any, goal_followup: str | None) -> None:
    """Chain whatever should run after ``running`` was released.  Order: a mid-turn user
    prompt wins over every auto follow-up (drain it, skip the rest); a leftover /steer is
    requeued first so it isn't dropped; then goal continuation, then completion
    notifications.  Each nested submit re-checks ``running`` under the lock."""
    steer = result.get("pending_steer") if isinstance(result, dict) else None
    if isinstance(steer, str) and steer.strip():
        with session["history_lock"]:
            _enqueue_prompt(session, steer, session.get("transport"))
    if _drain_queued_prompt(rid, sid, session):
        return
    if goal_followup and _goal_waits_for_paused_turn(session):
        goal_followup = None  # the paused turn's own end runs the goal judge again
    if goal_followup:
        with _session_turn_admission(session) as admitted:
            if not admitted or session.get("running"):
                return  # user already sent something — their turn wins
            if session.get("_turn_cancel_requested"):
                return  # the user pressed Stop; the goal resumes after their next prompt
            session["running"] = True
            session["_notif_turn_claim"] = object()  # _dispatch_followup_turn's failure release frees only this claim
        _dispatch_followup_turn(rid, sid, session, goal_followup, "goal continuation dispatch")
    # Safety net for completion events that arrived mid-turn.  Ownership is positive-proof
    # and compression-chain aware (same fail-closed gate as the poller): session B must
    # not consume session A's event.  Unclaimable events are requeued for the poller.
    try:
        from tools.process_registry import process_registry
        # _release_turn_scopes / _post_turn_housekeeping have released the worker's runtime scopes. Queue ownership,
        # notification policy and nested dispatch still belong to this session.
        from tools.process_registry_awaiting import drained_for
        from tools.process_registry_notifications import format_process_notification, should_surface_notification
        key = session.get("session_key", "")
        owns = lambda e: process_registry._owns_event(
            e, key, lambda evt: _session_owns_notification_event(sid, session, evt), e.get("type") == "async_delegation")
        # Every dequeued event's owner — this session's and any other session's — stays held until the foreign events
        # are requeued and ours are routed, so the reapers never see an owner whose notice is in nobody's hands.
        with _session_profile_runtime_scope(session), drained_for(process_registry, owns) as mine:
            deferred = []
            _notif_handle_ready(
                sid, session, [evt for evt in mine if should_surface_notification(evt)],
                session.setdefault("_notification_emitted", set()), process_registry,
                format_process_notification, deferred, owned=True)
            for event in deferred:
                process_registry.completion_queue.put(event)
    except Exception as _drain_exc:
        _hook_failure("completion queue drain", _drain_exc)


@dataclasses.dataclass(slots=True)
class _TurnRun:
    """Shared state of one turn thread.  ``agent`` is bound eagerly so except/finally always
    have one; ``error_retained`` makes the finally keep the failed inflight snapshot for
    resume replay; ``error_detail`` is the "tui turn finished" failure cause."""

    agent: Any
    one_turn_restore: Any
    terminal_callback: Any
    receipt_committed: bool
    scopes: _TurnScopes = dataclasses.field(default_factory=_TurnScopes)
    result: Any = None  # read after the finally for leftover /steer
    tts_queue: Any = None
    thinking_started: bool = False
    history: list = dataclasses.field(default_factory=list)
    history_version: int = 0
    compression_count: int | None = None
    run_kwargs: Any = None
    error_retained: bool = False
    error_detail: str = ""
    prompt_text: str = ""
    marker_key: str = ""
    # [daveey] The marker this turn recorded, read back at once: its identity is the only marker evidence the
    # turn-end outcome refresh may discount (tui_gateway/turn_outcome.concluding_turn_identity).
    own_marker: Any = None
    provider_retry_not_before: float | None = None  # selected kickoff epoch survives own-marker read failure
    display_kind: Any = None
    receipt_attempted: bool = False
    # [daveey] An automation turn (kanban_notice, process_complete): its display metadata and the one replay plan
    # its failure made (tui_gateway/automation_replay.py; the boundary row says the same thing).
    display_metadata: Any = None
    automation_text: str = ""
    automation_plan: Any = None
    # [daveey] Producer text (a trusted completion: terminal output etc.) is data, never @-reference syntax.
    literal_text: bool = False


def _history_row_ids(history: list) -> set:
    """Durable row ids the in-memory history stands for: each message's own id plus the ids a merge carrier
    absorbed (``_absorbed_row_ids``, kept by ``_merge_consecutive_users`` and the other repair passes)."""
    held: set = set()
    for m in history:
        if not isinstance(m, dict):
            continue
        if (rid := _message_row_id(m)) is not None:
            held.add(rid)
        held.update(r for r in (m.get("_absorbed_row_ids") or ()) if isinstance(r, int) and not isinstance(r, bool))
    return held


def _adopt_out_of_band_turns(session: dict) -> None:
    """Fold turns another surface appended to this session (Telegram reply, cron run) into the model-facing
    history before the turn snapshots it. The desktop already repaints them from the DB (#86588); without
    this the next prompt still ran on the in-memory history and the model never saw them (#42962).
    Foreign rows are the active rows between the highest ``_row_id`` the agent's own flushes stamped onto
    the in-memory messages (``sync_flushed_message_markers``; a local compaction re-stamps them too) and
    this turn's own user row, which ``_persist_submit_user_row`` already wrote (#111868). When a foreign
    row is a compaction summary the other surface rewrote the transcript under us, so the in-memory history
    is stale from the root and is re-hydrated from the DB the way ``session.resume`` does. Nothing stamped
    yet (seeded branch before its first turn) means nothing to adopt; a cold resume arrives stamped — but a
    record whose list was rebuilt from provider-format messages carries no stamp at all, so the row-id
    boundary cannot key on anything and the store-ahead fallback takes over (#81951)."""
    with session["history_lock"]:
        history, version = list(session.get("history") or ()), int(session.get("history_version", 0))
    # A merge carrier (a cold resume repairs user;user runs into their FIRST row) holds the rows it absorbed
    # too: they count as seen, or a newer absorbed row is "foreign", gets appended again and the turn's repair
    # welds it into the carrier a second time (n1+n2+n2+local, t_01a1895bbfae2d67).
    held = _history_row_ids(history)
    seen = max(held, default=None)
    ceiling = _message_row_id(session.get("_submit_user_row") or {})

    def _below_ceiling(rid) -> bool:
        return isinstance(rid, int) and (ceiling is None or rid < ceiling)
    if seen is None:
        _adopt_store_tail_without_row_ids(session, history, version, _below_ceiling)
        return

    def _foreign(rid) -> bool:
        return _below_ceiling(rid) and rid > seen and rid not in held
    # Keyset probe first: the common turn has nothing to adopt and must not pay a full transcript decode.
    # Address the live session, not session_key: a rotation moves the tip mid-session, so the parent
    # holds none of the foreign rows (Telegram reply, cron) this function exists to adopt and the model
    # silently never sees them (#123545).
    with _session_db(session) as db:
        try:
            newer = db.get_messages(_submit_row_target_key(session), after_id=seen) if db is not None else []
        except Exception:
            logger.debug("out-of-band history probe failed; turn runs on the in-memory history", exc_info=True)
            return
    newer = [row for row in newer if _foreign(row.get("id"))]
    if not newer:
        return
    rewritten = any(row.get("_compressed_summary") for row in newer)
    rows = _load_durable_truncation_history(session, repair_alternation=rewritten) or []
    keep = _below_ceiling if rewritten else _foreign
    tail = canonicalize_replay_history([m for m in rows if keep(_message_row_id(m))])
    if not tail:
        return
    with session["history_lock"]:
        if int(session.get("history_version", 0)) != version:
            return  # /compress, a rewind or a pivot marker landed meanwhile; the next turn re-derives
        session["history"] = tail if rewritten else history + tail
        session["history_version"] = version + 1


def _adopt_store_tail_without_row_ids(session: dict, history: list, version: int, below_ceiling) -> None:
    """Catch a live record up with the store when its in-memory messages carry NO durable ``_row_id``.

    ``_adopt_out_of_band_turns`` keys off the highest ``_row_id`` in memory; a record whose list was
    rebuilt from provider-format messages (the unstamped shape ``_resolve_truncate_row_id`` heals for
    rewind — #82959) carries none. A writer in ANOTHER process (the messaging gateway appending to the
    same session while the desktop's serve record holds it) was then silently dropped and the next
    provider request truncated to the early snapshot while the UI showed the full transcript (#81951).

    With no row ids there is no boundary to key on, so adoption is gated on proof instead: the durable
    lineage (below this turn's own user row, which ``_persist_submit_user_row`` already wrote and the turn
    appends itself) must be STRICTLY longer and its head must equal the in-memory view entry for entry.
    A diverged view (prefix mismatch, e.g. a rewind that has not landed locally), a store that is not
    ahead (an unflushed local tail is the fresher record) and an empty in-memory history (no head to
    prove against) are left alone.

    A compaction by another surface is the one rewrite that is NOT an append: the store then holds a
    ``_compressed_summary`` row the in-memory view has never seen, so the view is stale from the root and
    is re-hydrated from the DB like the stamped path does — a positional check alone would keep it because
    the compacted store is shorter.
    """
    rows = [m for m in _load_durable_truncation_history(session, repair_alternation=True) or []
            if below_ceiling(_message_row_id(m))]
    if not history:
        return
    known = {m.get("content") for m in history if isinstance(m, dict) and m.get("_compressed_summary")}
    if any(m.get("_compressed_summary") and m.get("content") not in known for m in rows):
        tail = canonicalize_replay_history(rows)
        with session["history_lock"]:
            if tail and int(session.get("history_version", 0)) == version:
                session["history"] = tail
                session["history_version"] = version + 1
        return
    if len(rows) <= len(history):
        return
    if not all(isinstance(mem, dict) and mem.get("role") == stored.get("role")
               and mem.get("content") == stored.get("content")
               for mem, stored in zip(history, rows)):
        return
    tail = canonicalize_replay_history(rows[len(history):])
    if not tail:
        return
    with session["history_lock"]:
        if int(session.get("history_version", 0)) != version:
            return  # a local rewrite landed meanwhile; the next turn re-derives
        session["history"] = history + tail
        session["history_version"] = version + 1


def _install_has_prior_sessions(session: dict) -> bool:
    """True when this install already has session rows beyond the current one.

    Mirrors ``gateway.session.SessionStore.has_any_sessions`` (the messaging
    first-contact gate): ``_run_prompt_submit`` persists the session's own row
    before the turn runs (``_ensure_session_db_row``), so a fresh install on
    its first-ever message holds exactly one row.
    """
    try:
        with _session_db(session) as db:
            return db is not None and db.session_count_ge(2)
    except Exception:
        logger.debug("session count probe failed for first-contact check", exc_info=True)
        return False


def _stage_first_contact_onboarding_note(session: dict, agent, history_empty: bool) -> None:
    """Stage the install's first-message onboarding note for THIS turn (#82750).

    The messaging gateway appends the consent-gated profile-build directive to
    the very first message ever (``_hmwa_first_contact_notes``); the
    TUI/Desktop surface never did, so a fresh install's first Desktop chat
    skipped the opt-in profile flow entirely. Stage the same note through
    ``agent._gateway_turn_context_notes`` — consumed by
    ``agent.turn_context`` on the user message — never the ephemeral system
    prompt, which must stay byte-stable for the conversation (prompt-cache
    invariant). Fires at most once per install: the directive path persists
    ``onboarding.seen.profile_build_offered`` before the turn runs.
    """
    try:
        from agent.onboarding import first_contact_turn_note
        from hermes_cli.config import load_config as _load_onboarding_config
        from hermes_constants import get_hermes_home

        note = first_contact_turn_note(
            _load_onboarding_config() or {},
            get_hermes_home() / "config.yaml",
            session_history_empty=history_empty,
            install_has_prior_sessions=_install_has_prior_sessions(session),
            onboarding_run_active="setup_beat" in (getattr(agent, "valid_tool_names", None) or ()),
        )
        if not note:
            return
        prior = getattr(agent, "_gateway_turn_context_notes", "") or ""
        agent._gateway_turn_context_notes = f"{prior}\n\n{note}" if prior else note
    except Exception:
        logger.debug("first-contact onboarding note failed", exc_info=True)


def _sync_agent_daybreak(agent) -> None:
    """``agent.daybreak`` for this turn, read inside the turn's profile scope once the final agent is selected,
    so a build that raced a flip, a model switch and a compute-host child all take the saved value. Only the
    owner's own surfaces carry it (agent.session_source.DAYBREAK_SOURCES): OpenAI allows no third-party use."""
    from agent.session_source import DAYBREAK_SOURCES
    if agent is not None:
        agent.daybreak = (getattr(agent, "platform", None) in DAYBREAK_SOURCES
                          and (_load_cfg().get("agent") or {}).get("daybreak") is True)


def _prepare_turn_input(sid: str, session: dict, st: _TurnRun, text: Any, images: list[str]):
    """Bind scopes, sync the agent, snapshot history, build the run message; returns
    ``(prompt, run_message, cols, streamer)`` or None when @-expansion was refused.
    Scopes fill field by field so a failure midway still leaves every bound token for the
    finally; the profile's terminal policy is bound too (a failed install leaves a
    fail-closed refusal scope).  The config-model sync is skipped under a /model --once
    override (not pinned as model_override, the sync would clobber it); a model picked
    mid-turn is applied first so the explicit pick wins over a config change."""
    from tools.approval_context import set_current_session_key
    scopes = st.scopes
    scopes.approval = set_current_session_key(session["session_key"])
    scopes.session_tokens = _set_session_context(session["session_key"], ui_session_id=sid)
    # Profile turn: that profile's home + secrets + terminal policy. Launch-profile turn: unscoped in a
    # single-profile process; once multiplexing is active (#68559 / #107422 residual) its OWN scope,
    # built from the env frozen at activation — get_secret() fails closed then, so an unscoped default
    # member's hosted-room turn otherwise died with UnscopedSecretError, and ambient TERMINAL_* a
    # secondary context poisoned must never become the launch turn's authority.
    scopes.profile = _profile_runtime_scope_tokens(session.get("profile_home"))
    # The sudo password callback is thread-local: without re-wiring here, sudo prompts
    # fall through to /dev/tty and hang the headless gateway (re-run is a no-op).
    _wire_callbacks(sid)
    if not st.one_turn_restore:
        # Skip the config-model sync while a /model --once override is active: the once-model is
        # intentionally not pinned as a session model_override (it must not persist), so without this guard
        # the sync would see "agent model != config model" and clobber the once-override back to the config
        # model before the turn runs (#29923 review defect). Any config.yaml change is adopted on the NEXT
        # turn, after the finally-restore below.
        _apply_pending_model_switch(sid, session)
        _sync_agent_model_with_config(sid, session)
        _sync_agent_compression_with_config(sid, session)
    _sync_agent_fallback_with_config(sid, session)  # chain added after the chat opened reaches this turn
    _sync_bot_capabilities(sid, session)  # Bot Chat: adopt Settings->Capabilities edits
    _adopt_out_of_band_turns(session)
    st.agent = agent = session["agent"]
    _sync_agent_daybreak(agent)
    # Snapshot after the model sync: a deferred switch's history mutation belongs to this turn.
    with session["history_lock"]:
        st.history = list(session["history"])
        st.history_version = int(session.get("history_version", 0))
    # Install-first-message onboarding (#82750): gateway parity for the TUI/Desktop
    # surface — no-op unless this is the install's very first message ever.
    _stage_first_contact_onboarding_note(session, agent, not st.history)
    _stage_onboarding_turn_note(sid, agent, not st.history)
    cwd = _session_cwd(session)
    _register_session_cwd(session)
    cols = session.get("cols", 80)
    streamer = make_stream_renderer(cols)
    prompt = text
    if isinstance(prompt, str) and "@" in prompt and not st.literal_text:
        from agent.context_references import preprocess_context_references
        from agent.model_metadata import get_model_context_length
        ctx_len = get_model_context_length(
            getattr(agent, "model", "") or _resolve_model(),
            base_url=getattr(agent, "base_url", "") or "",
            api_key=getattr(agent, "api_key", "") or "",
            provider=getattr(agent, "provider", "") or "",
            config_context_length=getattr(agent, "_config_context_length", None))
        ctx = preprocess_context_references(
            prompt, cwd=cwd, allowed_root=cwd, context_length=ctx_len)
        if ctx.blocked:
            _emit(
                "error", sid, {"message": "\n".join(ctx.warnings) or "Context injection refused."})
            return None
        prompt = ctx.message
    st.prompt_text = prompt if isinstance(prompt, str) else ""
    run_message: Any = _route_turn_images(agent, prompt, images) if images else prompt
    from agent.notification_presentation import event_presentation_muted
    if not event_presentation_muted("message.delta", sid):
        st.tts_queue, st.thinking_started = _start_turn_voice()
    # Per-turn API-message notes: barge mid-speech, reactions, HUD surface (per-turn state
    # that must not touch the byte-stable system prompt).
    from tools.tts_streaming import SPEECH_INTERRUPTED_NOTE, take_speech_interrupted
    if take_speech_interrupted():
        run_message = _prepend_note(run_message, SPEECH_INTERRUPTED_NOTE)
    run_message = _prepend_note(run_message, _pending_reaction_notes(session))
    agent._voice_turn_pending = bool(session.pop("voice_turn", False))  # auxiliary.voice_chat route
    return prompt, _prepend_note(run_message, _hud_surface_note(session)), cols, streamer


def _invoke_agent(
    sid: str, session: dict, st: _TurnRun, prompt: Any, run_message: Any, streamer,
    images: list[str], display_kind: str | None, display_metadata: dict | None,
    turn_author: dict | None = None, text: Any = None) -> None:
    """Wire the streaming callbacks and run the conversation into ``st.result``.
    ``text`` is the turn's raw submit, matched against the row staged by prompt.submit."""
    agent = st.agent
    st.compression_count = getattr(getattr(agent, "context_compressor", None), "compression_count", None)
    # Bot Chat mirrors gateway.stream_consumer: deltas are withheld while the reply could still
    # be a bare silence marker ("NO"->"NO_REPLY") or its last line a closing one
    # ("Paris.\n\nNO"), so a marker is never shown or spoken (the client keeps streamed text
    # when message.complete is "").
    from gateway.response_filters import SilenceMarkerStreamHold
    hold = SilenceMarkerStreamHold() if _is_bot_mode_session(session) else None

    def _stream(delta):
        if getattr(agent, "_mute_notification_reply", False):
            return
        if hold is not None and isinstance(delta, str):
            delta = hold.feed(delta)
            if not delta:
                return
        _emit_delta(delta)

    from hermes_cli.web_turn_stages import current
    trace = current()  # Capture this turn, including callbacks on provider-owned threads.

    def _emit_delta(delta):
        with session["history_lock"]:
            _append_inflight_delta(session, delta)
        payload = {"text": delta}
        if trace is not None:
            payload["latency_trace"] = trace.wire()
            if isinstance(delta, str) and delta.strip():
                trace.mark("first_token")
        if streamer and (r := streamer.feed(delta)) is not None:
            payload["rendered"] = r
        if st.tts_queue is not None and isinstance(delta, str):
            st.tts_queue.put(delta)
        _emit("message.delta", sid, payload)

    # Interim assistant text (commentary beside tool calls, pre-nudge final answer) is sealed
    # by the desktop as its own segment instead of being lost to message.complete.
    def _interim_assistant_cb(text: str, *, already_streamed: bool = False) -> None:
        if getattr(agent, "_mute_notification_reply", False):
            return
        _emit("message.interim", sid, {"text": text, "already_streamed": already_streamed})
    agent.interim_assistant_callback = (
        _interim_assistant_cb if _load_interim_assistant_messages() else None)
    # A synthesized turn is typed at turn START so a crash persist writes a timeline event,
    # not a raw user bubble; the post-turn stamp is the fallback for an older agent.
    st.run_kwargs = run_kwargs = {
        "conversation_history": list(st.history),
        "stream_callback": _stream,
        "persist_user_message": (
            _build_persist_user_message(prompt, images, run_message) if images else prompt)}
    try:
        run_params = inspect.signature(agent.run_conversation).parameters
    except (TypeError, ValueError):
        run_params = {}
    if "task_id" in run_params:
        run_kwargs["task_id"] = session["session_key"]
    if display_kind and "persist_user_display_kind" in run_params:
        run_kwargs["persist_user_display_kind"] = display_kind
    if display_metadata and "persist_user_display_metadata" in run_params:
        run_kwargs["persist_user_display_metadata"] = display_metadata
    if turn_author and "turn_author" in run_params:
        run_kwargs["turn_author"] = turn_author
    if "prelude" in run_params:
        from agent.onboarding_session import onboarding_prelude
        prelude = onboarding_prelude(agent, st.history)
        if prelude is not None:
            run_kwargs["prelude"] = prelude
    submitted_row = session.get("_submit_user_row")
    _adopt_submit_user_row(session, agent, run_kwargs["persist_user_message"], text)
    # Only this invocation's adopted row is eligible; a prior turn's pending slot is not.
    if getattr(agent, "_pending_cli_user_message", None) is not submitted_row:
        submitted_row = None
    # Live-rename hook: auto-titling fires inside the turn prologue.
    _title_key = session.get("session_key") or sid
    agent._on_session_title = lambda t, _src, _k=_title_key: _emit(
        "session.title", sid, {"session_id": _k, "title": t})
    _usage_stop, _usage_thread = _start_usage_ticker(sid, agent)
    # [daveey] Core-update pause: consulted by the agent loop at each step boundary of this turn only.
    from tui_gateway.update_pause import boundary_pause_hook, effective_pause_key, install_clarify_pause_provider, \
        start_mid_tool_cancel
    pause_key = effective_pause_key(session, st.marker_key)
    agent.step_boundary_pause = boundary_pause_hook(session, pause_key, carried=not st.marker_key) \
        if pause_key else None
    # A notice can redo its first request only when its own FULL prompt is durable. Carried,
    # failed or truncated markers cannot recover this input after a pre-turn pause.
    notice_secured = (display_kind == "kanban_notice" and session.pop("_first_request_prompt_secured", False)
                      and st.own_marker is not None and st.own_marker.get("prompt") == text)
    agent.update_pause_first_request = bool(st.marker_key) and (display_kind == "auto_continue" or bool(notice_secured))
    # [daveey] Provider-retry deadline custody for THIS turn's own marker only (empty key = carried notice: none).
    from agent import provider_retry_deadline
    from tui_gateway.update_pause import provider_retry_hooks
    _retry_stamp, _retry_clear = provider_retry_hooks(session, st.marker_key, st.own_marker)
    provider_retry_deadline.install(
        agent, stamp=_retry_stamp, clear=_retry_clear,
        restored=((st.own_marker or {}).get("provider_retry_not_before") or st.provider_retry_not_before)
        if st.marker_key else None)
    if st.provider_retry_not_before is not None and not _retry_stamp:
        # Failed own-marker readback: serve the epoch, but cannot park it safely.
        agent.step_boundary_pause = None
        pause_key = ""
    _mid_tool_stop = None
    if pause_key:
        install_clarify_pause_provider()  # a blocked clarify is withdrawn so the pause can land
        _mid_tool_stop = start_mid_tool_cancel(session, pause_key, agent)  # so is a long tool call, after a grace
    try:
        from agent.notification_presentation import notification_turn, event_presentation_muted
        from gateway.session_context import get_session_env
        from hermes_cli.kanban_stop_context import bind_turn
        # Stop-only owner authority lives exactly as long as this interactive turn (kanban_stop_ended).
        with bind_turn(getattr(agent, "session_id", None) or session.get("session_key"),
                       source=get_session_env("HERMES_SESSION_SOURCE", ""),
                       profile=get_session_env("HERMES_SESSION_PROFILE", "")), \
                notification_turn(agent, muted=event_presentation_muted("message.delta", sid), session_id=sid):
            st.result = agent.run_conversation(run_message, **st.run_kwargs)
            # A held last line that never became a marker is part of the reply: deliver it.
            if hold is not None and (rest := hold.finish()) and not getattr(agent, "_mute_notification_reply", False):
                _emit_delta(rest)
        if isinstance(st.result, dict) and st.result.get("failure_reason") == "session_busy":
            # Durable admission can lose a race after the gateway's ownership preflight.
            # The facade has not staged this user row or run the model in that case.
            _retain_unadmitted_submit_row(st.result["messages"], submitted_row)
            if submitted_row is not None and getattr(agent, "_pending_cli_user_message", None) is submitted_row:
                agent._pending_cli_user_message = None
    finally:
        agent.step_boundary_pause = None
        agent.update_pause_first_request = False
        provider_retry_deadline.reset(agent)
        if _mid_tool_stop is not None:
            _mid_tool_stop()
        # Stop AND join before anything emits: a tick surviving past message.complete would
        # roll the client's usage back to a stale snapshot (unbounded join: same worst case).
        _usage_stop.set()
        _usage_thread.join()


def _absorb_turn_result(
    sid: str, session: dict, st: _TurnRun, text: Any, display_kind: str | None, display_metadata
) -> str | None:
    """Stamp, restore /moa, commit history, re-sync the session key; returns the history warning."""
    result, agent = st.result, st.agent
    if display_kind and isinstance(text, str):
        # Post-turn fallback stamp of a synthesized turn's display kind (DB row + result).
        db = getattr(agent, "_session_db", None)
        current_session_id = getattr(agent, "session_id", None) or session.get("session_key")
        if db is not None:
            try:
                db.set_latest_matching_message_display_kind(
                    current_session_id, role="user", content=text, display_kind=display_kind,
                    display_metadata=display_metadata)
            except Exception:
                logger.debug("failed to stamp synthetic display kind", exc_info=True)
        if isinstance(result, dict) and isinstance(result.get("messages"), list):
            for message in reversed(result["messages"]):
                if message.get("role") == "user" and message.get("content") == text:
                    message["display_kind"] = display_kind
                    if display_metadata:
                        message["display_metadata"] = display_metadata
                    break
    if "moa_one_shot_restore" in session:
        # Undo a /moa one-shot through the switch path: resetting model_override alone
        # would leave the live client pinned to MoA after the in-place switch_model().
        _restore = session.pop("moa_one_shot_restore", None)
        # Restore the model the user was on before the /moa one-shot. See #53444.
        if isinstance(_restore, dict):
            _prev_override = _restore.get("override")
            _prev_model = _restore.get("model")
            _prev_provider = _restore.get("provider")
            if _prev_override is None:
                session.pop("model_override", None)
            else:
                session["model_override"] = _prev_override
            if _prev_model:
                _raw = (
                    f"{_prev_model} --provider {_prev_provider}" if _prev_provider else _prev_model)
                try:
                    _apply_model_switch(
                        sid, session, _raw, confirm_expensive_model=False,
                        pin_session_override=bool(_prev_override),
                        persist_override=False, count_switch=False)  # session-internal restore, never config.yaml
                except Exception as _moa_restore_exc:
                    logger.warning("MoA one-shot model restore failed: %s", _moa_restore_exc)
        elif _restore is None:
            session.pop("model_override", None)
        else:
            session["model_override"] = _restore
    status_note = None
    if isinstance(result, dict):
        if isinstance(result.get("messages"), list):
            status_note = _commit_turn_history(session, result, st.history, st.history_version)
        # Auto-compression may have rotated agent.session_id: sync session_key before
        # title/goal/finalize use it, keep pending_title (user intent), restart the slash
        # worker so worker-backed commands target the live session.
        # Fix for #20001.
        _sync_session_key_after_compress(
            sid, session, clear_pending_title=False, restart_slash_worker=True)
    return status_note


def _persisted_turn_receipt(st: _TurnRun, raw: Any, status: str) -> dict | None:
    """Committed row addresses of this turn (``agent.persisted_turn_receipt``); the pre-turn
    prefix is unchanged when every history row kept its committed row id."""
    from agent.persisted_turn_receipt import committed_row_id, persisted_turn_receipt

    messages = st.result.get("messages")
    if not isinstance(messages, list):
        return None  # no turn suffix to address (failed/preflight turns never staged history)
    return persisted_turn_receipt(
        messages, getattr(st.agent, "_persist_user_message_idx", None), st.history,
        raw, status,
        compression_unchanged=type(st.compression_count) is int and st.compression_count == getattr(
            getattr(st.agent, "context_compressor", None), "compression_count", None),
        prefix_row_matches=lambda before, after: (
            committed_row_id(before) is not None and committed_row_id(before) == committed_row_id(after)))


def _structured_outcome_fields(result: dict) -> dict:
    """Machine-readable outcome fields message.complete carries next to the text."""
    fields: dict = {}
    # transform_llm_output may rewrite the final after streaming: the renderer must treat
    # this payload as the authoritative replacement even without a prefix relationship.
    if result.get("response_transformed"):
        fields["response_transformed"] = True
    # Structured billing-wall descriptor: the client renders recovery without re-parsing text.
    if _billing_block := result.get("billing_block"):
        fields["billing"] = _billing_block
        fields["failure_reason"] = result.get("failure_reason")
    if result.get("failure_reason") == "session_busy":
        # Another writer held the chat and the message never ran: Desktop gives the words back
        # to the composer (apps/desktop/src/store/refused-sends.ts).
        fields["failure_reason"] = "session_busy"
    return fields


def _complete_turn_payload(session: dict, st: _TurnRun, status_note: str | None, cols: int):
    """``(payload, raw, status)`` for message.complete; retains/clears the inflight turn and
    settles the hosted-room terminal receipt."""
    result, agent = st.result, st.agent
    _surface_system_interrupt(result)
    # Advisory {layer, code, retryable} descriptor; computed before the retain so resume
    # replay carries the same one, and before the text so the fallback copy can use it.
    _error_surface = None
    if _result_status(result) == "error":
        try:
            from agent.error_surface import build_error_surface_from_result
            _error_surface = build_error_surface_from_result(
                result, provider=str(getattr(agent, "provider", "") or ""),
                model=str(getattr(agent, "model", "") or ""))
        except Exception:
            _error_surface = None
    if result.get("failure_reason") == "session_busy":
        _error_surface = {"layer": "gateway", "code": "SESSION_NOT_OWNED", "retryable": False}
    raw, status, last_reasoning = _turn_outcome(result, _error_surface)
    # Safety refusal, standalone tui_gateway owner: the agent flushed the refused turn to its durable
    # transcript at turn start, but result["messages"] is already the clean pre-refusal history. This
    # path owns the session's SessionDB directly and never reaches the gateway's owner cleanup, so drop
    # the refused turn durably HERE too — else a /resume or reopen re-sends the blocked content and the
    # deterministic filter re-locks the chat (#149708 review). Best-effort; the live refusal notice was
    # already delivered.
    if result.get("failure_reason") == "content_policy_blocked":
        from agent.turn_failure_copy import refused_turn_display_notice
        from hermes_state_rewind import retain_refused_turn_for_display
        retain_refused_turn_for_display(
            getattr(agent, "_session_db", None), getattr(agent, "session_id", None),
            notice=refused_turn_display_notice(result), boundary_row_id=result.get("refused_turn_boundary_row_id"))
    # The receipt verifies the stored row's body, which keeps the model's text as written;
    # only the delivered copy drops a silence marker.
    receipt = _persisted_turn_receipt(st, raw, status)
    if _is_bot_mode_session(session):
        raw = _bot_mode_delivery_text(raw, successful=status == "complete")
    payload = {"text": raw, "usage": _get_usage(agent), "status": status}
    if receipt:
        payload["persisted_turn"] = receipt
    if last_reasoning:
        payload["reasoning"] = last_reasoning
    if status_note:
        payload["warning"] = status_note
    # A runtime that delivers its final message as an interim (the Codex app-server bridge routes every
    # completed agentMessage there) never sets response_previewed; the client would render it twice (#125951).
    was_delivered = getattr(agent, "_interim_text_was_delivered", None)
    if result.get("response_previewed") or (callable(was_delivered) and was_delivered(raw) is True):
        payload["response_previewed"] = True
    # Only the agent's reuse site sets this; never inferred from equal text (a model may say the same words twice).
    if raw and result.get("response_reused"):
        payload["response_reused"] = True
    payload.update(_structured_outcome_fields(result))
    if rendered := render_message(raw, cols):
        payload["rendered"] = rendered
    error_value = result.get("error")
    final_text = result.get("final_response")
    has_partial_text = bool(
        result.get("partial") and isinstance(final_text, str)
        and final_text.strip() and final_text.strip() != str(error_value or "").strip())
    with session["history_lock"]:
        if status == "error":
            # Retain the failed turn: resume's inflight payload is the only carrier of the
            # failure if this frame is lost to a disconnect.
            if has_partial_text and not (session.get("inflight_turn") or {}).get("assistant"):
                # Non-streaming results need a replay body too; keep existing streamed segments intact.
                _append_inflight_delta(session, raw)
            _fail_inflight_turn(session, error_value, error_surface=_error_surface)
            st.error_retained = True
            st.error_detail = _turn_failure_detail(
                error_value, result.get("failure_reason"), st.prompt_text)
        else:
            _clear_inflight_turn(session)
    if status == "error":
        payload["error"] = str(error_value or raw)
        payload["recoverable"] = True
        # Desktop distinguishes retained answer text from error copy using this flag.
        if has_partial_text:
            payload["partial"] = True
        if _error_surface:
            payload["error_surface"] = _error_surface
    if st.terminal_callback is not None:
        st.receipt_attempted = True
        st.terminal_callback({
            "status": {"interrupted": "cancelled", "error": "failed"}.get(status, "settled"),
            "text": raw if isinstance(raw, str) else str(raw),
            **({"error": str(error_value or raw)} if status == "error" else {})})
        st.receipt_committed = True
    if st.receipt_committed:
        _hold_refused_turn(session, st.marker_key, getattr(st, "display_kind", None), _error_surface)
        # [daveey] concluding_key: update_pause's lost-marker WARNING skips a marker this turn really retires.
        _retire_turn_marker(session, st.marker_key, concluding_key=st.marker_key)
    return payload, raw, status


def _recover_turn_exception(sid: str, session: dict, st: _TurnRun, e: BaseException) -> None:
    """Except-path of the turn: crash log, history restore, terminal error frame."""
    import traceback
    with contextlib.suppress(Exception):
        os.makedirs(os.path.dirname(_CRASH_LOG), exist_ok=True)
        with open(_CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(
                f"\n=== turn-dispatcher exception · "
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} · sid={sid} ===\n")
            f.write(traceback.format_exc())
    print(f"[gateway-turn] {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    # A finalizer exception can leave in-memory history at the turn-start snapshot.
    _restore_agent_history_after_turn_error(session, st.agent)
    if st.terminal_callback is not None and not st.receipt_attempted:
        st.receipt_attempted = True
        try:
            st.terminal_callback({"status": "failed", "text": "", "error": str(e)})
            st.receipt_committed = True
        except Exception:
            logger.exception("hosted room terminal receipt commit failed")
    try:
        # Same terminal error frame shape as the returned-error path.
        _emit_terminal_turn_error(sid, session, e, retire_marker=st.receipt_committed)
        st.error_retained = True
        st.error_detail = _turn_failure_detail(e, type(e).__name__, st.prompt_text)
    except Exception as emit_exc:
        print(
            f"[gateway-turn] terminal error emit failed: {type(emit_exc).__name__}: {emit_exc}",
            file=sys.stderr, flush=True)
        _emit("error", sid, {"message": str(e)})


def _release_turn_scopes(sid: str, session: dict, st: _TurnRun) -> None:
    """Finally-path, before settlement: drop snapshots, end turn audio, undo a one-turn model, reset the
    approval and session-context scopes. The profile scope stays bound, whole, for housekeeping."""
    # Drop both pre-turn history snapshots before asking glibc to return pages (a test
    # inspects these two locals by name).
    history, run_kwargs = st.history, st.run_kwargs
    history.clear()
    if isinstance(run_kwargs, dict):
        run_kwargs.clear()
    if st.thinking_started:
        with contextlib.suppress(Exception):
            from tools.voice_mode import stop_thinking_sound
            stop_thinking_sound()
    if st.tts_queue is not None:
        st.tts_queue.put(None)  # end-of-text sentinel — flush + finish speaking
    if st.one_turn_restore:
        try:
            _restore_agent_model_runtime(st.agent, st.one_turn_restore)
            _restart_slash_worker(sid, session)
            _persist_live_session_runtime(session)
            _persist_live_session_system_prompt(session)
        except Exception:
            logger.debug("TUI one-turn model restore failed", exc_info=True)
    scopes = st.scopes
    with contextlib.suppress(Exception):
        if scopes.approval is not None:
            from tools.approval_context import reset_current_session_key
            reset_current_session_key(scopes.approval)
    _clear_session_context(scopes.session_tokens)


def _post_turn_housekeeping(sid: str, session: dict, st: _TurnRun) -> None:
    """Best-effort tail AFTER the turn settled: a slow trim must not hold the bookend (#131740)."""
    try:  # while the session's profile scope is still bound (its own config, secrets and policy)
        from hermes_cli.mem_trim import trim_memory
        # Every OTHER session must be idle (#58576).
        if _sessions_quiescent(exclude=sid):
            trim_memory(reason="tui turn completion", collect=False)
    except Exception:
        logger.debug("post-turn memory trim failed", exc_info=True)
    if st.scopes.profile is not None:
        st.scopes.profile.reset()


# Bounded so a contended state.db cannot hold ``_sessions_lock``; a skipped heal is retried on the next prompt.
_ROUTING_REOPEN_PATIENCE_S = 0.5


def _routing_provenance_db(session: dict):
    """The session's own SessionDB for :func:`_reopen_routed_session_row`, or a ``None`` context."""
    try:
        return _session_db(session)
    except Exception:
        logger.debug("could not resolve the session db for routing provenance", exc_info=True)
        return contextlib.nullcontext(None)


def _reopen_routed_session_row(db, sid: str, session: dict) -> None:
    """Routing provenance for #106459, called under ``_sessions_lock`` while this backend still has the
    session registered and is about to start a turn for it: an explicit-close stamp on its row missed a
    live conversation, so it is cleared (the gateway's #54878 stale-route self-heal, which this backend
    lacked). ``_pop_session_by_id`` claims teardown under the same lock and sets ``_closing`` before
    ``_finalize_session`` stamps, so a close of THIS session is either not written yet or already stops
    the turn -- it is never cleared here. Best-effort: a failure never blocks the turn."""
    session_id = getattr(session.get("agent"), "session_id", None)  # the compression tip this turn writes
    if db is None or not session_id:
        return
    try:
        db.reopen_if_explicitly_closed(
            session_id, provenance=f"TUI session {sid} is still registered and accepting a turn",
            patience_s=_ROUTING_REOPEN_PATIENCE_S)
    except Exception:
        logger.debug("routing-provenance reopen failed for %s", session_id, exc_info=True)


def _run_prompt_submit(rid, sid, session, text, **kwargs):
    from tui_gateway.turn_admission import stage
    with stage(session, inherit=True):
        return _run_admitted_prompt(rid, sid, session, text, **kwargs)


def _run_admitted_prompt(
    rid, sid: str, session: dict, text: Any, *, display_kind: str | None = None,
    display_metadata: dict | None = None, image_paths: list[str] | None = None,
    queued_prompt_generation: int | None = None,
    terminal_callback: Callable[[dict[str, Any]], None] | None = None,
    turn_author: dict | None = None, auto_continue: bool = True,
    report_ownership_refusal: bool = True, input_origin: str = "", replay_delivery=None, latency_ids=None) -> bool:
    # Every dispatch binds the session's own row (session_key, real source) before the turn writes:
    # the synthesized turns that enter here directly (crash auto-continue, queued-prompt drain,
    # wake-ups) bypass prompt.submit's persist, and a row-less turn is otherwise materialized by
    # the token-accounting guard as an anonymous session (#111999).
    if _ensure_session_db_row(session) is False:
        logger.warning(
            "prompt dispatch: session store unavailable for %s — this turn may not persist",
            session.get("session_key") or sid)
    admitted = _admit_prompt_turn(
        sid, session, text, image_paths, queued_prompt_generation, display_kind, display_metadata,
        report_ownership_refusal=report_ownership_refusal)
    if admitted is None:
        from tui_gateway.turn_admission import refusal_spared_live_turn, settle
        if not refusal_spared_live_turn():  # never the live turn's admission ref
            with session["history_lock"]:
                settle(session)
        return False
    images, agent = admitted
    # [daveey] pre_llm_call's input_origin (tui_gateway/human_input.py): set every turn, so an injected turn
    # (Kanban notice, auto-continue, queued drain) reads "" instead of the last client submit's origin.
    agent._input_origin = input_origin
    from gateway.warning_notifications import diagnostic_turn_muted
    from agent.notification_presentation import notification_config_snapshot
    with _session_profile_runtime_scope(session):
        notification_config = notification_config_snapshot()
        muted = diagnostic_turn_muted(display_metadata, "tui", notification_config)
    if muted:
        display_kind = "hidden"
    # The ONE INFO record proving a prompt was accepted by THIS process; ties ui sid,
    # session_key and the agent's live session_id together.  No prompt content is logged.
    _turn_started_monotonic = time.monotonic()
    _turn_started_wall = time.time()
    logger.info(
        # Desktop/TUI observability (#86647): this is the ONE INFO record proving a Desktop/TUI prompt was
        # accepted by THIS process, and it ties together every id a rotation-mute trace needs — the UI
        # session id, the gateway session_key, and the agent's live session_id (which compression rotates
        # independently of the other two). Before this line a Desktop request left no trace in agent.log at
        # all ("0 platform=desktop" — see #86647), so a muted window was structurally indistinguishable from
        # a request that never arrived.
        "tui prompt accepted: ui_session=%s session_key=%s agent_session_id=%s "
        "kind=%s chars=%s images=%d",
        sid, session.get("session_key") or "", getattr(agent, "session_id", "") or "",
        display_kind or "user", len(text) if isinstance(text, str) else "-", len(images))
    # The turn's wire identity: _emit stamps its message.* frames from it (stream_segments.py), so the
    # frames are the same here and in a compute-host child; dropped in run_body's finally.
    from tui_gateway.stream_segments import SESSION_KEY, TurnSegments  # bound functions run in server's globals
    session[SESSION_KEY] = segments = TurnSegments()
    if not muted:
        _emit("message.start", sid)

    def run_body():
        # RPC-dispatcher ContextVars do not follow onto this thread: rebind the transport
        # before any tool can commission a child (delegate_task captures it as authority).
        transport_token = bind_transport(session.get("transport"))
        runtime_session_token = _current_runtime_session_record.set(session)
        st = _TurnRun(
            session["agent"], session.pop("one_turn_model_restore", None), terminal_callback,
            receipt_committed=terminal_callback is None)
        st.provider_retry_not_before = session.get("_auto_continue_provider_retry_not_before")
        st.marker_key = _record_turn_marker(session, text, auto_continue=auto_continue and terminal_callback is None,
            notification_category=(display_metadata or {}).get("notification_category"))
        from tui_gateway.turn_outcome import own_turn_marker, refresh_turn_start_outcome
        st.own_marker = own_turn_marker(session, st.marker_key)
        refresh_turn_start_outcome(session, st.agent)
        st.display_kind = display_kind
        st.display_metadata = display_metadata
        from tui_gateway import automation_replay  # [daveey] a failed automation turn's copy and its one replay
        automation_replay.install_failure_copy(st, text)
        st.literal_text = bool((display_metadata or {}).get("producer_admission"))
        goal_followup = None
        concluding = None
        from hermes_cli import execution_timing as _et
        _turn_t0 = time.perf_counter_ns()
        _turn_c0 = time.thread_time_ns()
        _turn_err = False
        try:
            with _et.stage("turn_stages", "prepare_input"):
                prepared = _prepare_turn_input(sid, session, st, text, images)
            if prepared is None:
                if st.terminal_callback is not None and not st.receipt_attempted:
                    st.receipt_attempted = True
                    st.terminal_callback({
                        "status": "failed", "text": "", "error": "Context injection refused."})
                    st.receipt_committed = True
                return
            prompt, run_message, cols, streamer = prepared
            from hermes_cli.web_turn_stages import turn_scope
            profile = profile_name_for_home(session.get("profile_home")) or _current_profile_name()
            with turn_scope(latency_ids, session.get("session_key") or sid, profile):
                with _et.stage("turn_stages", "invoke_agent"):
                    _invoke_agent(
                        sid, session, st, prompt, run_message, streamer, images, display_kind,
                        display_metadata, turn_author, text)
            with _et.stage("turn_stages", "absorb_result"):
                status_note = _absorb_turn_result(
                    sid, session, st, text, display_kind, display_metadata)
            from tui_gateway import update_pause  # [daveey] before the marker is retired: a user Stop beats the pause
            with _et.stage("turn_stages", "complete_payload"):
                payload, raw, status = _complete_turn_payload(session, st, status_note, cols)
            if status == "error":  # [daveey] module calls: harnesses rebind this body with minimal globals
                automation_replay.plan_for_turn(st, st.result)

            if status == "complete":
                # Before message.complete: the desktop re-reads the sign-in offer on that event.
                from tui_gateway.free_tier_task_done import note_task_done
                note_task_done(session, st.result, st.agent, display_kind)
            # Payload construction may yield to Stop. Decide and publish under the same lock
            # that drops the pause, rather than carrying a pre-construction pause snapshot.
            with update_pause.publication_lock(session):
                # [daveey] A carried turn's pause is announced too; its watcher is re-armed in the finally.
                pause_key = update_pause.effective_pause_key(session, st.marker_key)
                paused_for_update = update_pause.pause_stands(session, pause_key, st.result)
                if paused_for_update:
                    update_pause.announce_pause(sid, payload)
                _record_stop_notice(session, status)
                _emit("message.complete", sid, payload)
                if paused_for_update and st.marker_key:
                    update_pause.start_in_place_watcher(sid, session, st.marker_key)
            from tui_gateway.turn_outcome import turn_sid, concluding_turn_identity
            concluding = concluding_turn_identity(st.agent, st.own_marker)
            _schedule_refused_turn_retry(sid, session, st.marker_key, concluding,
                outcome_sid=turn_sid(session, st.agent))
            if status == "complete":
                # [daveey] This turn's context carried any failed delivery already in the transcript.
                automation_replay.cancel_carried(st.marker_key, str(session.get("session_key") or ""),
                                                 profile_home=session.get("profile_home"), through=_turn_started_wall)
                automation_replay.cancel_durable(session.get("profile_home"),
                                                 (st.marker_key, str(session.get("session_key") or "")),
                                                 _turn_started_wall)
            automation_replay.schedule_for_turn(session, st)

            goal_followup = _goal_followup_after_turn(sid, session, st.result, status, raw)
            if status == "complete":
                with _et.stage("turn_stages", "post_turn"):
                    _after_complete_turn(sid, session, st, raw)
            # Goal judge + loop tick evaluation mutate persisted state AFTER message.complete: publish the
            # structured control snapshot now so the Desktop card never paints the pre-judge turn count.
            _publish_session_control_snapshot(sid, session, only_if_present=True)
        except Exception as e:
            _turn_err = True
            logger.exception("Prompt turn failed")
            _recover_turn_exception(sid, session, st, e)
            automation_replay.plan_for_turn(st, {"error": f"{type(e).__name__}: {e}"})
            automation_replay.schedule_for_turn(session, st)
        except BaseException:
            # SystemExit (ConfigBackendUnavailable) / KeyboardInterrupt still run finally;
            # do not record those exits as a successful turn_total.
            _turn_err = True
            raise
        finally:
            _et.record(
                "turn_stages",
                "turn_total",
                wall_ns=time.perf_counter_ns() - _turn_t0,
                cpu_ns=time.thread_time_ns() - _turn_c0,
                error=_turn_err,
            )
            # Capture before admission reopens: the reused agent may then hold the next turn's lease.
            from tui_gateway.turn_outcome import turn_sid, concluding_turn_identity
            if concluding is None:
                concluding = concluding_turn_identity(st.agent, st.own_marker)
            outcome_sid = turn_sid(session, st.agent)
            automation_replay.remove_failure_copy(st)
            _release_turn_scopes(sid, session, st)
            try:  # a raising settle step must not skip the trim / HERMES_HOME reset
                _current_runtime_session_record.reset(runtime_session_token)
                reset_transport(transport_token)
                from tui_gateway.turn_admission import settle_prompt_state
                settle_prompt_state(session, st)
                with session["history_lock"]:
                    if session.get(SESSION_KEY) is segments:
                        session.pop(SESSION_KEY)
                    if not session.get("_exit_keeps_turn_marker"):
                        # [daveey] The turn ran; a notice it carried without a marker of its own (one carried
                        # a core-update pause) is delivered. A backend exit's interrupt keeps it reportable.
                        from tui_gateway.session_notifications import COMPLETION_UNSECURED
                        session.pop(COMPLETION_UNSECURED, None)
                # Closing bookend of "tui prompt accepted" — exactly one per accepted prompt.
                # agent.session_id is re-read because compression may have rotated it (an
                # accepted/finished pair whose id changed IS a rotation trace).
                if isinstance(st.result, dict):
                    status = _result_status(st.result)
                else:
                    status = "error" if st.error_retained else "complete"
                logger.info(
                    "tui turn finished: ui_session=%s session_key=%s agent_session_id=%s status=%s "
                    "error_retained=%s duration=%.1fs%s",
                    sid, session.get("session_key") or "", outcome_sid,
                    status, st.error_retained, time.monotonic() - _turn_started_monotonic,
                    st.error_detail)
                # Backstop for turns that never reached a terminal frame.
                if st.receipt_committed:
                    _retire_turn_marker(session, st.marker_key, concluding_turn=concluding,
                                        concluding_key=st.marker_key)
                    with session["history_lock"]:
                        if session.get("_active_turn_marker_key") == st.marker_key:
                            session.pop("_active_turn_marker_key", None)
                        from tui_gateway.turn_admission import owns
                        if owns(session):
                            session.pop("_hosted_room_task", None)
                with session["history_lock"]:
                    from tui_gateway.turn_admission import owns
                    if owns(session):
                        session.pop("_auto_continue_scheduled", None)
                _emit_settled_session_info(sid, session, st.agent)
            finally:
                try:
                    from tui_gateway.turn_outcome import refresh_turn_outcome
                    refresh_turn_outcome(session, concluding_turn=concluding, session_id=outcome_sid)
                    _post_turn_housekeeping(sid, session, st)
                finally:
                    _rearm_carried_pause_watcher(sid, session, st)
        return st.result, goal_followup
    def run():
        permitted = replay_delivery is None
        try:
            if replay_delivery is not None:
                permitted = replay_delivery.admit()
        finally:
            if replay_delivery is not None and not permitted:
                replay_delivery.cleanup()
                from tui_gateway.turn_admission import owns
                with session["history_lock"]:
                    if owns(session):
                        session["running"] = False
                        _clear_inflight_turn(session)
                        if session.get(SESSION_KEY) is segments:
                            session.pop(SESSION_KEY)
        if not permitted:
            return
        from agent.notification_presentation import notification_turn
        # _prepare_turn_input owns profile binding for the worker. The context
        # here only gates presentation; do not introduce a second runtime scope.
        from agent.notification_presentation import notification_policy_snapshot
        with notification_policy_snapshot(agent, "tui", notification_config), notification_turn(agent, muted=muted, session_id=sid):
            followup = run_body()
        if followup is not None:
            _run_post_turn_followups(rid, sid, session, *followup)
    # The handle is resolved BEFORE _sessions_lock: a profile session opens its own SessionDB through the
    # state registry, and _sessions_lock gates every create/close/prompt on this backend. The worker's
    # admission is retained before it too: that takes history_lock, and session.resume/activate hold
    # history_lock while they take _sessions_lock (a resume racing this submit deadlocked the backend).
    # [daveey] The notice commit (start_synthesized_turn) marks before _sessions_lock for the same reason.
    work = _prepare_session_work(run, name=f"prompt-turn-{sid}", session=session)
    if replay_delivery is not None:
        replay_delivery.bind_work(work)
    spawning = started = False
    try:
        with start_synthesized_turn(session) as commit:
            with _routing_provenance_db(session) as routing_db, _sessions_lock:
                registered = _sessions.get(sid)
                can_start = (work is not None and not session.get("_closing")
                             and (registered is None or registered is session))
                if can_start:
                    # Only a registered session is proof the conversation is routed here; an unregistered one may
                    # still run its turn, but its stamp stays (#106459).
                    if registered is session:
                        _reopen_routed_session_row(routing_db, sid, session)
                    # Under _sessions_lock: the exit fence check and the start are one commit (exit_job_receipts);
                    # spawns only, so the close-race check above stays atomic.
                    spawning = True
                    started = commit(lambda: work.start(abort_on_error=False)) is not None
                    can_start = started
    except BaseException:
        # Out here _sessions_lock is released: both clean-ups take history_lock. A started worker owns its own.
        if spawning and not started:
            work.abort()
        elif work is not None and not started:
            work.cancel()
        raise
    if work is not None and not can_start:
        work.cancel()
    if not can_start:
        # Closing bookend of "tui prompt accepted" for a turn that never started (admission re-held, closing).
        logger.info("tui prompt refused: ui_session=%s session_key=%s kind=%s cause=%s", sid,
                    session.get("session_key") or "", display_kind or "user",
                    "admission" if work is None else "closing" if session.get("_closing") else "not_started")
        from tui_gateway.turn_admission import owns
        with session["history_lock"]:
            if owns(session):
                session["running"] = False
                _clear_inflight_turn(session)
            if session.get(SESSION_KEY) is segments:
                session.pop(SESSION_KEY)
    return can_start


def register(server) -> None:
    """Publish this module's helpers onto ``server``, rebound to its globals."""
    bind_module(globals(), server, skip=("_",))
