"""Plain-language decision brief for the stranded-park backstop. [daveey]"""
from __future__ import annotations

import json
import re


def _data(raw):
    try:
        value = json.loads(raw or '{}')
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _text(value, limit=300):
    return ' '.join(str(value or '').split())[:limit]


def reason(entry):
    data = entry['payload'] if entry else {}
    disposition = data.get('disposition')
    detail = disposition.get('summary') if isinstance(disposition, dict) else None
    why = detail or data.get('summary') or data.get('reason') or data.get('error')
    if isinstance(why, str) and why not in ('decision_pending', 'scope_stopped', 'capability_unavailable'):
        tag = re.match(r'\s*(\[stop_on=[a-z_]+\])\s*', why)  # kanban_retain.tool_args: keep the category as written
        rest = why[tag.end():] if tag else why
        return _text((tag.group(1) + ' ' if tag else '') + rest.replace('_', ' '))
    return {'spend_budget_triaged': 'The work reached its budget for further attempts.',
            'decision_retained': 'The decision owner kept the work stopped; further work has not been authorized.',
            'safety_refused': 'The provider refused the work; a budget decision cannot authorize another attempt.'}.get(
                entry['kind'] if entry else '', 'The work is stopped and has no active owner to finish it.')


def context(conn, row, entry):
    """Use the real source, not the generated wrapper's routing instructions, as the work summary."""
    wrapper = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='administrative_decision' "
                           "ORDER BY id DESC LIMIT 1", (row['id'],)).fetchone()
    source = None
    if wrapper and row.get('created_by') == 'kanban-spend-budget':
        source_id = _data(wrapper[0]).get('root_task')
        found = conn.execute('SELECT * FROM tasks WHERE id=?', (source_id,)).fetchone()
        source = dict(found) if found else None
    work = source or row
    first = next((line.strip().lstrip('# ').strip() for line in str(work.get('body') or '').splitlines()
                  if line.strip()), '')
    summary = _text(first or work.get('title') or 'Unfinished work')
    return summary, reason(entry), source is not None


_STOP_ON_RE = re.compile(r'\[stop_on=([a-z_]+)\]')
_SAFETY_CAUSES = frozenset({'safety_refusal', 'provider_safety_refusal'})
_STOP_EVENT_KINDS = frozenset({
    'decision_retained',
    'spend_budget_triaged',
    'scope_stopped',
    'gave_up',
    'safety_refused',
    'blocked',
})
_RESET_EVENT_KINDS = frozenset({
    'done',
    'completed',
    'replan_completed',
    'replan_applied',
    'replan_requested',
    'auto_replan_requested',
})


def _stop_signals(conn, target_id, entry):
    """Inspect stop_on, cause, and consecutive non-converging stop count for ``target_id``."""
    stop_on = None
    cause = None
    texts = []
    if isinstance(entry, dict):
        p = entry.get('payload') if isinstance(entry.get('payload'), dict) else {}
        disp = p.get('disposition') if isinstance(p.get('disposition'), dict) else {}
        stop_on = p.get('stop_on') or disp.get('stop_on')
        cause = p.get('cause') or disp.get('reason') or (entry.get('kind') if entry.get('kind') in ('scope_stopped', 'safety_refused') else None)
        texts.extend(x for x in (disp.get('summary'), p.get('summary'), p.get('reason'), p.get('error')) if isinstance(x, str))

    cols = {r[1] for r in conn.execute('PRAGMA table_info(task_events)').fetchall()}
    run_col = 'run_id' if 'run_id' in cols else 'NULL AS run_id'
    ts_col = 'created_at' if 'created_at' in cols else 'NULL AS created_at'
    rows = conn.execute(
        f"SELECT id, kind, payload, {run_col}, {ts_col} FROM task_events "
        "WHERE task_id=? ORDER BY id DESC LIMIT 100",
        (target_id,),
    ).fetchall()
    episodes = []
    seen = set()
    last_ts = None
    for row in rows:
        eid, kind, raw, run_id, ts = row[0], row[1], row[2], row[3], row[4]
        if kind in _RESET_EVENT_KINDS:
            break
        if kind not in _STOP_EVENT_KINDS:
            continue
        p = _data(raw)
        disp = p.get('disposition') if isinstance(p.get('disposition'), dict) else {}
        if not stop_on:
            stop_on = p.get('stop_on') or disp.get('stop_on')
        if not cause:
            cause = p.get('cause') or disp.get('reason') or (kind if kind in ('scope_stopped', 'safety_refused') else None)
        if len(episodes) == 0:
            texts.extend(x for x in (disp.get('summary'), p.get('summary'), p.get('reason'), p.get('error')) if isinstance(x, str))
        if kind == 'blocked' and p.get('block_kind') == 'lane_gate':
            continue
        ep_key = p.get('episode_uid') or p.get('episode') or (f'run:{run_id}' if run_id is not None else None)
        if ep_key:
            if ep_key in seen:
                continue
            seen.add(ep_key)
            episodes.append(ep_key)
        else:
            if last_ts is not None and ts is not None and abs(float(last_ts) - float(ts)) <= 5.0:
                continue
            episodes.append(f'event:{eid}')
        last_ts = ts

    if not stop_on:
        for t in texts:
            m = _STOP_ON_RE.search(t)
            if m:
                stop_on = m.group(1)
                break
            if 'needs_david_physically' in t:
                stop_on = 'needs_david_physically'
                break
    return (
        str(stop_on).strip().lower() if stop_on else None,
        str(cause).strip().lower() if cause else None,
        len(episodes),
    )


def request(conn, row, entry, age, evidence):
    from hermes_cli.kanban_spend_decision import execution_restricted, pending
    from hermes_cli.kanban_human_request import validate_human_request
    summary, why, administrative = context(conn, row, entry)
    tid = row['id']
    held = pending(conn, tid)
    restricted = execution_restricted(conn, tid)
    # The stopped card an Unblock releases (kanban_release): this card, or the one this decision card was filed for.
    from hermes_cli import kanban_release
    waiting, runs = kanban_release.held(conn, tid), kanban_release.default_runs()
    from hermes_cli.kanban_refusal_receipt import restricted as safety_restricted
    unsafe = bool(waiting) and safety_restricted(conn, waiting)
    stop_on, cause, consecutive_stops = _stop_signals(conn, waiting or tid, entry)
    if cause in _SAFETY_CAUSES or stop_on in _SAFETY_CAUSES:
        unsafe = True
    # The offer is stamped on the ask below; the click releases only an ask that carries it (kanban_release.offered).
    offer = None if unsafe else kanban_release.offer(conn, tid)
    stopped = waiting if unsafe else (offer or {}).get('task')
    if stopped:
        resume = ('No release: a provider safety hold stays on the work; the click only records that refusal.'
                  if unsafe else
                  f'Release {"the stopped work" if administrative else "this card"} to finish its acceptance: {runs} '
                  'more runs under a goal-level scope; it can be stopped again. Safety holds still apply.')
        drop = ('Dismiss this decision notice; source work stays stopped with no further spend; reopen to reconsider.'
                if administrative else
                'Archive this card and leave its work unfinished; no further spend; reopen to reconsider.')
        # Never blindly recommend Release when the stop requires David physically, hit a scope boundary,
        # hit a provider safety refusal, or looped >= 2 consecutive non-converging stops.
        if unsafe:
            recommendation = 'B - avoid authorizing more work without a bounded proposal.'
        elif stop_on == 'needs_david_physically':
            recommendation = (
                'B - this work needs David physically before an agent can progress; do not blindly release '
                'another run (complete the physical step first, replan around it, or archive).'
            )
        elif cause == 'scope_stopped' or consecutive_stops >= 2:
            recommendation = (
                'B - replan with a bounded proposal or archive; releasing unchanged after a scope stop or '
                f'{max(1, consecutive_stops)} non-converging stops is unlikely to finish.'
            )
        else:
            recommendation = 'A - release it to finish; the stop was an ordinary budget pause, not a scope/physical/safety hold.'
    elif administrative:
        resume = ('Return the decision to an agent to record your direction; source work stays stopped, '
                  'with no further spend until separately authorized.')
        drop = 'Dismiss this decision notice; source work stays stopped with no further spend; reopen to reconsider.'
        recommendation = 'B - keep the existing stop until there is an explicit reason to authorize more work.'
    elif held or restricted:
        resume = ('Ask the owner to record a bounded scope and budget decision; no automatic restart or spend. '
                  'Existing safety and scope restrictions still apply.')
        drop = 'Archive this card and leave its work unfinished; no further spend; reopen to reconsider.'
        recommendation = 'B - avoid authorizing more work without a bounded proposal.'
    else:
        resume = 'Return the unchanged work to an agent; uses more execution budget; it can be stopped again.'
        drop = 'Archive this card and leave its work unfinished; no further spend; reopen to reconsider.'
        recommendation = 'B - leave work stopped rather than restart it without a current owner or plan.'
    # Preserve the existing Unblock/Archive transition contract. Explicit choices currently turn
    # even an archive-valued answer into an unblock; describe the two real controls in the brief.
    release = ("Unblock = no release: a provider safety hold stays and the click only records that refusal"
               if unsafe else
               f"Unblock = release it to finish with {runs} more runs under a goal-level scope "
               f"(`hermes kanban release {stopped}`); safety holds still apply" if stopped else
               f"Unblock = ask the owner to record a bounded decision; the button cannot release this hold. "
               f"For an ordinary budget stop use `hermes kanban promote {tid} --reason '<what changed>'`; "
               "scope renewal and safety gates still apply" if held or restricted else
               "Unblock = return this decision to an agent (not permission to run the source work)" if administrative else
               "Unblock = it goes back to work as it is")
    request = validate_human_request({
        'action': f"Decide how to handle: {summary}. {release}; archive = {drop}",
        'why_human': (f"Tried: checking for an active owner and a usable request after {age // 3600}h stopped. "
                      "Only you can: choose whether to dismiss this work or give its owner new direction."),
        'interaction': 'approval',
        'scope': (f"Situation: {summary} {why}\nOptions:\nA) Unblock: {resume}\nB) Archive: {drop}\n"
                  f"Recommend: {recommendation}\nIf you do nothing, the work stays stopped with no further spend."),
        'evidence': evidence,
    }, kind=row.get('block_kind'))
    if offer:  # after validation, which drops the field from any supplied request: only this producer sets it
        request[kanban_release.STAMP] = offer
    return request
