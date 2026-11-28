"""PanelModel v1: pure presentation reducer. No stores, clocks, RPCs or authority writes.

The canonical outcome is consumed, never inferred from the section counts. Execution
observations use core's shared projector; the optional projector argument enables
core-free fixture tests without a second implementation of evidence semantics.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from hermes_session_state_brief import parse_brief
import hermes_session_state_relative_text as _relative
from hermes_session_state_relative_text import relative
SECTIONS = ('needs_you', 'stuck', 'running', 'waiting', 'ready', 'done')
TERMINAL = {'done', 'archived', 'cancelled', 'canceled', 'resolved', 'withdrawn'}
ACTIVE = {'running', 'review', 'ready', 'todo', 'blocked', 'scheduled', 'triage'}
STUCK_S = 7200
# A quiet session's board bundle is fully re-read only every QUIET_FULL_EVERY_S (300 s, dashboard/feed.py); card
# events recompute it at once. Within that cadence plus slack an older snapshot is still the current parked state, so a
# delivery wait (CI, deploy, clock) keeps its light-blue colour; past it the colour drops to the uncoloured default.
HISTORICAL_DELIVERY_S = 360
DELIVERY_KINDS = frozenset({'ci', 'deploy', 'clock', 'card'})  # light-blue/purple waits; 'agent' still drops when aged


def obj(value):
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or '{}')
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def published_status(outcome):
    """Validate the backend wire envelope; never derive a replacement from rows or legacy kind."""
    status = outcome.get('status')
    def wire_integer(value):
        # JSON has one number type: match Number.isSafeInteger after parsing in Desktop.
        return type(value) in (int, float) and 0 <= value <= 9007199254740991 and value == int(value)

    if not isinstance(status, dict) or not wire_integer(status.get('status_version')) or status['status_version'] != 1:
        return None
    for key in ('revision', 'generation'):
        if not wire_integer(status.get(key)):
            return None
    if not all(isinstance(status.get(k), dict) for k in ('identity', 'coverage', 'presentation')):
        return None
    identity, coverage, paint = (status[k] for k in ('identity', 'coverage', 'presentation'))
    if not all(isinstance(identity.get(k), str) and identity[k] for k in ('gateway', 'profile', 'session_id', 'owner_epoch')):
        return None
    if coverage.get('state') not in ('complete', 'unknown') or paint.get('stripe') not in ('attention', 'blocked', 'done', 'none', 'stuck', 'waiting'):
        return None
    for value in (coverage.get('reasons'), paint.get('reason_codes')):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            return None
    if status.get('kind') not in ('decision', 'done', 'muted', 'running', 'unresolved', 'waiting'):
        return None
    if paint['stripe'] == 'done' and (coverage['state'] != 'complete' or status['kind'] != 'done'):
        return None
    return status


def text(value):
    return value if isinstance(value, str) else ''


def flat(value):
    return ' '.join(text(value).split())


def number(value):
    try:
        return float(value or 0)
    except (ValueError, TypeError):
        return 0


def seconds(value):
    n = number(value)
    return n / 1000 if n > 1e11 else n


# Emoji-presentation symbols the Desktop fonts draw as tofu (a Hermes-bug title carried "⛔"). Plain text symbols
# such as ⚠ ✓ → stay: they render everywhere.
_EMOJI_RANGES = (
    (0x1F000, 0x1FAFF), (0x231A, 0x231B), (0x23E9, 0x23F3), (0x23F8, 0x23FA),
    (0x25FD, 0x25FE), (0x2614, 0x2615), (0x2648, 0x2653), (0x267F, 0x267F),
    (0x2693, 0x2693), (0x26A1, 0x26A1), (0x26AA, 0x26AB), (0x26BD, 0x26BE),
    (0x26C4, 0x26C5), (0x26CE, 0x26CE), (0x26D4, 0x26D4), (0x26EA, 0x26EA),
    (0x26F2, 0x26F3), (0x26F5, 0x26F5), (0x26FA, 0x26FA), (0x26FD, 0x26FD),
    (0x2705, 0x2705), (0x270A, 0x270B), (0x2728, 0x2728), (0x274C, 0x274C),
    (0x274E, 0x274E), (0x2753, 0x2755), (0x2757, 0x2757), (0x2795, 0x2797),
    (0x27B0, 0x27B0), (0x27BF, 0x27BF), (0x2B1B, 0x2B1C), (0x2B50, 0x2B50),
    (0x2B55, 0x2B55), (0xFE0F, 0xFE0F), (0x200D, 0x200D), (0x20E3, 0x20E3),
)


def clean(value):
    """Display text without emoji glyphs the fonts cannot draw, whitespace collapsed."""
    return flat(''.join(c for c in text(value) if not any(lo <= ord(c) <= hi for lo, hi in _EMOJI_RANGES)))


def short_dur(value):
    n = max(0, int(value))
    if n < 60:
        return f'{n}s'
    m, h, d = n // 60, n // 3600, n // 86400
    if d:
        return f'{d}d' + (f' {h % 24}h' if h % 24 else '')
    if h:
        return f'{h}h' + (f' {m % 60}m' if m % 60 else '')
    return f'{m}m'


def ago(at, now):
    n = max(0, int(now - at))
    return 'just now' if n < 60 else f'{n // 60} min ago' if n < 3600 else f'{n // 3600} h ago' if n < 86400 else f'{n // 86400} d ago'


def pacific(at):
    return datetime.fromtimestamp(at, ZoneInfo('America/Los_Angeles')).strftime('%Y-%m-%d %H:%M %Z')


QUIET_S = 20 * 60  # a running card with no event this long reads "quiet" (Stuck takes over at STUCK_S)


def where_text(row):
    """Where the run is, in one short word: a worker name, hub, pool, or the owning gateway."""
    m = text(row.get('run_machine'))
    if m == 'worker-pool':
        return 'pool'
    return m or (text(row.get('gateway')) if row.get('gateway') not in (None, '', 'local') else '')


def model_text(row):
    """`class:deep` -> `deep`, `claude-opus-5-5` -> `opus-5-5`; '' when unknown."""
    return ', '.join(p for p in (re.sub(r'^(class:|claude-)', '', s.strip()) for s in text(row.get('run_model')).split(',')) if p)


def failures_text(row):
    """`3 failures` when the card's failed-run count is a positive integer, else '' (missing/unreadable shows nothing)."""
    n = row.get('failed_runs')
    if type(n) is not int or n <= 0:
        return ''
    return f'{n} failure' + ('' if n == 1 else 's')


def money(usd):
    return f'${usd:.2f}' if usd < 100 else f'${usd:,.0f}'


def tokens_text(n):
    return f'{n / 1e9:.1f}B tokens' if n >= 1e9 else f'{n / 1e6:.1f}M tokens' if n >= 1e6 else f'{n // 1000}k tokens' if n >= 1000 else f'{n} tokens'


def done_meta(row):
    """Done row: `42m · 2 restarts · $3.10` (how long its runs took, restarts, dollars), or None without stats.

    Dollars are the worker-reported cost, else the run's tokens at its model's API list price; `~` marks a sum
    missing runs it could not price (a class-routed run records no concrete model). With no priced run at all
    the token count stands in, never a made-up dollar figure."""
    s = obj(row.get('run_stats'))
    whole = lambda v: v if type(v) is int and v > 0 else 0
    runs, secs, priced, reported, tokens = (whole(s.get(k)) for k in ('runs', 'run_seconds', 'priced_runs', 'usage_runs', 'tokens'))
    usd = s.get('cost_usd')
    usd = float(usd) if isinstance(usd, (int, float)) and not isinstance(usd, bool) and usd > 0 else 0.0
    if not runs:
        return None
    restarts = runs - 1
    cost = ('~' if priced < reported else '') + money(usd) if usd and priced else tokens_text(tokens) if tokens else ''
    detail = ' · '.join(p for p in [short_dur(secs) if secs else '',
                                    f'{restarts} restart' + ('' if restarts == 1 else 's') if restarts else '', cost] if p)
    spend = (f'{money(usd)} for {priced} of {reported} runs with usage (reported cost, else tokens at API list price)'
             if usd and priced else 'cost unknown')
    line = ' · '.join(p for p in [f'{runs} run' + ('' if runs == 1 else 's'), f'run time {short_dur(secs)}' if secs else '',
                                  tokens_text(tokens) if tokens else '', spend] if p)
    return {'detail': detail, 'details': [line]}


def run_meta(row, state, progress, now, *, wire=False):
    """Running/review row detail: `worker-a4 · opus-5-5 · 12m · 2 failures` (or `quiet 25m`), plus full-word details lines."""
    where, model = where_text(row), model_text(row)
    since = seconds(row.get('current_run_started_at')) or seconds(row.get('started_at'))
    quiet = bool(progress) and now - progress >= QUIET_S
    age = lambda at: relative(at, 'ago') if wire else ago(at, now)
    run_for = (relative(since, 'elapsed') if wire else short_dur(now - since)) if 0 < since <= now else ''
    last = (f'last event{" " + row["activity_kind"] if row.get("activity_kind") else ""} {age(progress)}' if progress else 'last event unknown')
    head = ['in review'] if state == 'review' else []
    detail = ' · '.join(p for p in [*head, where, model, f'quiet {relative(progress, "elapsed") if wire else short_dur(now - progress)}' if quiet else run_for or (age(progress) if progress else ''), failures_text(row)] if p) or 'running'
    details = [' · '.join(p for p in [f'card {row.get("id")}' if row.get('id') else '', f'assignee {row["assignee"]}' if row.get('assignee') else '',
                                      f'model {row["run_model"]}' if row.get('run_model') else '', f'on {where}' if where else '',
                                      f'board {row["board"]}' if row.get('board') not in (None, '', 'default') else ''] if p),
               ' · '.join(p for p in [f'started {age(since)}' if 0 < since <= now else '', last] if p)]
    return {'detail': detail, 'details': [d for d in details if d], 'quiet': quiet}


def key(row):
    return ':'.join(str(row.get(k) or ('default' if k in ('profile', 'board') else ''))
                    for k in ('gateway', 'profile', 'board', 'id'))


def target(row):
    return {k: row.get(k) for k in ('id', 'gateway', 'profile', 'board')}


def serving_row(raw, bundle):
    """A copy of one listed task with the identity the reducer keys it by.

    Only serving-gateway rows inherit serving coordinates. Replica/unknown
    ownership is never repaired into local decision authority.
    """
    row = dict(raw)
    if not row.get('remote') and row.get('source') != 'replica' and row.get('ownership_state') != 'unknown':
        for field in ('gateway', 'profile'):
            if not row.get(field) and bundle.get(field):
                row[field] = bundle[field]
    row.setdefault('board', 'default')
    return row


def session_target(row):
    """The chat that owns a card (its `session_id`), on the card's own gateway/profile; None when unknown."""
    sid = row.get('session_id')
    if not isinstance(sid, str) or not sid.strip():
        return None
    return {'session': sid.strip(), 'gateway': row.get('gateway') or '', 'profile': row.get('profile') or 'default'}


def row_view(row, kind='card'):
    actions = []
    if kind == 'card':
        actions.append({'kind': 'open_card', 'label': 'Open card', 'target': target(row)})
        session = session_target(row)
        if session:
            actions.append({'kind': 'open_session', 'label': 'Open session', 'target': session})
    return {'id': str(row.get('id') or ''), 'key': key(row), 'kind': kind,
            'gateway': row.get('gateway') or '', 'profile': row.get('profile') or 'default',
            'board': row.get('board') or 'default', 'title': clean(row.get('title')) or str(row.get('id') or 'task'),
            'detail': '', 'details': [], 'actions': actions}


SKEW_S = 120  # worker clocks run a little ahead of the hub's; core rejects `now < observed_at` outright
# Why a producer sent no usable execution evidence. The card is then described by its board status, never by a
# made-up liveness claim, but it is not "status unknown" either: nothing contradicts the board.
PRODUCER_GAPS = frozenset({'no_run_identity', 'producer_sent_no_observations', 'no_observation_for_card',
                           'hub_replica_not_source_evidence', 'missing_qualified_identity', 'no_observation'})


def _newest_observation(records):
    stamps = []
    for r in records:
        if isinstance(r, dict):
            stamps.append(r.get('observed_at'))
            stamps.extend(s.get('observed_at') for s in r.get('required_sources') or [] if isinstance(s, dict))
    return max([s for s in stamps if type(s) in (int, float) and 0 <= s < 8.64e12] or [0])


def observation(row, now, kind, projector=None):
    """Exact execution identity selection, same order as Desktop chipObservation.

    A worker clock a little ahead of the reading clock is not a contradiction: `now` is lifted to the newest
    observation when it is at most SKEW_S ahead (a larger lead stays core's `clock_inconsistent`).
    """
    records = row.get('execution_observations')
    if not isinstance(records, list):
        return {'state': 'unknown', 'unknown_reason': 'hub_replica_not_source_evidence' if row.get('replica') or row.get('source') == 'replica' else 'producer_sent_no_observations'}
    candidates = []
    for r in records:
        identity = obj(r.get('identity')) if isinstance(r, dict) else {}
        if identity.get('kind') != kind or identity.get('work_id') != row.get('work_id', row.get('id')):
            continue
        if any(row.get(k) and k in identity and row[k] != identity[k] for k in ('gateway', 'profile', 'board')):
            continue
        candidates.append(r)
    if not candidates:
        return {'state': 'unknown', 'unknown_reason': 'no_observation_for_card'}
    newest = _newest_observation(candidates)
    if now < newest <= now + SKEW_S:
        now = newest
    if projector is None:
        try:
            from hermes_cli.execution_observations import select, identity_key
        except ImportError:
            return {'state': 'unknown', 'unknown_reason': 'sdk_projector_unavailable'}
        identities = {identity_key(r.get('identity')) for r in candidates}
        if len(identities) > 1:
            return {'state': 'unknown', 'unknown_reason': 'ambiguous_execution_identity', 'sourced': True}
        out: dict = dict(select(candidates, identity=candidates[0]['identity'], now=now), sourced=True)
        # A replica row carries no run id, so its identity is no execution identity: the producer gave no run
        # evidence. That is a gap in what was sent, not an invalid request by the reader.
        if out.get('unknown_reason') == 'invalid_requested_identity' and identities == {None}:
            out['unknown_reason'] = 'no_run_identity'
        return out
    return projector(candidates, now=now)


_URL = re.compile(r'https?://[^\s)\]]+')
_HASHY = re.compile(r'\b(?:core|mods)?(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b(?:…|\.\.\.)?')
WAIT_MAX = 100  # one short phrase; the full text is a Details line
REASON_MIN = 32  # a clock row shows at least this much of its prerequisite, whatever the timer and location take
REASON_FULL = 500


def _recorded(wait):
    """The park's own structured facts (core `kanban_wait_info.park_semantics`), type-checked; absent on older cores."""
    def words(key):
        return flat(wait.get(key))[:REASON_FULL] if isinstance(wait.get(key), str) else ''
    watching = wait.get('watching')
    backstop = wait.get('backstop_at')
    return {'reason': words('prerequisite'), 'actor': words('next_actor'),
            'watching': [w for w in watching if isinstance(w, str)] if isinstance(watching, list) else [],
            'backstop': backstop if isinstance(backstop, (int, float)) and not isinstance(backstop, bool) and 0 < backstop < float('inf') else None}


def _withdraw_wait(v, *, preserve_category=True):
    """Withdraw a row's live producer authority (`wait_kind`, ETA) but keep its last-known wait category.

    `last_wait_kind` is colour only: the row box and the waiting pip keep the category the row last showed
    (a known CI wait stays blue), while the text says `status unknown · last known: …`. It never renders an
    ETA, never sets the header dot and never vouches that the producer is still live."""
    kind = v.pop('wait_kind', None) or v.get('last_wait_kind')
    v.pop('wait_eta', None)
    if kind and preserve_category:
        v['last_wait_kind'] = kind
    else:
        v.pop('last_wait_kind', None)


def wait_category(v):
    """The one colour category a waiting row or pip paints: its live wait kind, else its last-known one."""
    return v.get('wait_kind') or v.get('last_wait_kind')


# Row-box palette partitions (Desktop `pipCategory` paints the same pips): overdue triage red on any row,
# and waiting rows by wait category. Order is fixed so expiry recomputation and the hub agree.
_WAIT_PARTITION = {'agent': 'blue', 'ci': 'blue', 'clock': 'blue', 'card': 'blue', 'deploy': 'violet'}
_PARTITION_ORDER = ('red', 'blue', 'violet', 'plain')


def _partition(section, v):
    if v.get('attention') == 'triage_overdue':
        return 'red'
    return _WAIT_PARTITION.get(wait_category(v), 'plain') if section == 'waiting' else 'plain'


def section_pips(section, views):
    """One numbered square per row-box colour in a section, counting each displayed row exactly once.

    A waiting square carries `wait_kind` only when all of its rows hold live authority, else the
    last-known category (`last_wait_kind`, colour only). Mixed sections show several squares (two amber
    plus one blue, never three of one colour); their counts sum to the section count.
    """
    label = {'needs_you': 'needs you', 'running': 'running'}.get(section, section)
    parts = {}
    for v in views:
        parts.setdefault(_partition(section, v), []).append(v)
    pips = []
    for part in _PARTITION_ORDER:
        rows = parts.get(part)
        if not rows:
            continue
        pip = {'section': section, 'count': len(rows), 'label': label}
        if part == 'red':
            pip['attention'] = 'triage_overdue'
        elif part in ('blue', 'violet'):
            kinds = [wait_category(v) for v in rows]
            kind = 'agent' if 'agent' in kinds else kinds[0]
            pip['wait_kind' if all(v.get('wait_kind') for v in rows) else 'last_wait_kind'] = kind
        pips.append(pip)
    return pips


def _drop_park(v, park_lines):
    """Withdraw a row's current park attestation: exactly the park's own Details lines, never a diagnostic's."""
    v.pop('wait_reason', None)
    v.pop('wait_next_actor', None)
    v['details'] = [d for d in v['details'] if d not in park_lines]


def clock_line(clock, location=''):
    """`waiting on <reason> · <timer>`: the reason takes what the timer and location leave of WAIT_MAX (never
    under REASON_MIN); the timer and location are never clipped. No reason says so instead of naming a cause."""
    reason, tail = flat(_HASHY.sub('', _URL.sub('', clock['reason']))), clock['tail']
    if not reason:
        return f'waiting · reason unavailable · {tail}{location}'
    room = max(REASON_MIN, WAIT_MAX - len('waiting on  · ') - len(_relative._TOKEN.sub('00h 00m', tail)) - len(location))
    if len(reason) > room:
        reason = reason[:room - 1].rstrip() + '…'
    return f'waiting on {reason} · {tail}{location}'


def _pr_number(row, urls, on):
    """The PR a CI wait is about: the card's own pr_url, a /pull/N link in the wait, else the one PR its title names."""
    for blob in (text(row.get('pr_url')), *urls):
        m = re.search(r'/pull/(\d+)', blob)
        if m:
            return m[1]
    found = {g for m in re.finditer(r'\bPRs?\s*#?(\d+)|#(\d{3,6})\b', f'{on} {text(row.get("title"))}') for g in m.groups() if g}
    return found.pop() if len(found) == 1 else ''


def _deploy_target(row, urls, on):
    """` · <repo> PR #N` for a deploy wait on a PR, else ` · <the producer's named target>`, else ''.

    Hashes and URLs never inline (they stay in the Details `Waiting on:` line); the target is clipped short.
    """
    for blob in (*urls, text(row.get('pr_url'))):
        m = re.search(r'github\.com/[^/\s]+/([^/\s]+)/pull/(\d+)', blob)
        if m:
            return f' · {m[1]} PR #{m[2]}'
    pr = _pr_number(row, urls, on)
    if pr:
        return f' · PR #{pr}'
    body = flat(_HASHY.sub('', _URL.sub('', re.sub(r'^deploy\b', '', on, flags=re.IGNORECASE))))
    body = re.sub(r'\s{2,}', ' ', body.replace('…', ' ')).strip(' ·:;,')
    while (shorter := re.sub(r'\s+(?:for|and|/|·)$', '', body).strip(' ·:;,')) != body:
        body = shorter  # a removed hash leaves its connective dangling
    if len(body) > WAIT_MAX:
        body = body[:WAIT_MAX - 1].rstrip() + '…'
    return f' · {body}' if body else ''


def wait_info(row, now, *, wire=False):
    """What a parked card waits on, as one short human phrase.

    Returns `{text, raw, urls}`: `text` for the row line, `raw` the producer's own wording (a Details line, only
    when it differs), `urls` for an Open action. Never inlines a URL, commit hash or run reference.
    """
    wait = obj(row.get('wait'))
    eta = {k: wait.get(k) for k in ('waited_since', 'expected_s', 'estimate_source')}
    on = text(wait.get('waiting_on'))
    since = number(wait.get('waiting_since'))
    if not on:
        return {'text': '', 'raw': '', 'urls': []}
    match = re.match(r'the clock until (\d{4}-\d\d-\d\d) (\d\d:\d\d) UTC\b', on)
    recorded = _recorded(wait)
    if match:
        try:
            due = datetime.fromisoformat(f'{match[1]}T{match[2]}:00+00:00').timestamp()
        except (ValueError, OverflowError, OSError):
            return {'text': 'waiting · reason unavailable (invalid clock)', 'raw': on, 'urls': []}
        # The prerequisite is the producer's own `awaiting.why`; the clock is only when it is next checked.
        # Cores before `park_semantics` carry it inside balanced parentheses.
        rest = on[match.end():].strip()
        legacy, depth = '', 0
        for i, char in enumerate(rest if rest.startswith('(') else ''):
            depth += (char == '(') - (char == ')')
            if depth == 0:
                legacy = flat(rest[1:i])[:REASON_FULL]
                break
        reason = recorded['reason'] or legacy
        # Only core names who ends the wait. An older core's label cannot tell a plain timer from an event watch
        # with a clock backstop, so the actor stays unknown rather than defaulting to the clock.
        actor = recorded['actor']
        backstop = bool(recorded['backstop'])
        watched = recorded['watching']
        watch = (f'watching {len(watched)} card{"" if len(watched) == 1 else "s"}' if watched else
                 'watching ' + actor.split(' (')[0] if backstop and actor else '')
        age = f'{relative(since, "elapsed") if wire else short_dur(now - since)}' if 0 < since <= now else ''
        if due >= now:
            timer = f'{relative(due, "remaining") if wire else short_dur(due - now)} left ({"backstop" if backstop else "until"} {pacific(due)})'
        else:
            timer = f'{"⚠ " if now - due >= 1800 else ""}overdue by {relative(due, "elapsed") if wire else short_dur(now - due)} ({"backstop " if backstop else ""}was due {pacific(due)})'
        clock = {'reason': reason, 'tail': ' · '.join(p for p in (watch, age, timer) if p)}
        crossings = (math.nextafter(due, math.inf), due + 1800)
        return {'text': clock_line(clock), 'clock': clock, 'raw': on if on != match[0] and not recorded['reason'] else '',
                'next_change_at': next((at for at in crossings if at > now), None),
                'due_at': due,
                'urls': [], 'kind': 'clock', 'eta': eta, 'prerequisite': reason, 'next_actor': actor,
                'next_check': f'{"clock backstop" if backstop else "the clock"} at {pacific(due)}'}
    urls = [u.rstrip('.,;') for u in _URL.findall(on)]
    age = f' · {relative(since, "elapsed") if wire else short_dur(now - since)}' if 0 < since <= now else ''
    head = re.match(r'(ci|deploy)\b', on, re.IGNORECASE)
    kind = head[1].lower() if head else ''
    if head and head[1].lower() == 'ci':
        pr = _pr_number(row, urls, on)
        phrase = 'waiting on CI' + (f' · PR #{pr}' if pr else '')
    elif head:
        # Name what is being deployed: "waiting on deploy" alone does not say which PR or service it is.
        phrase = ('waiting on hub deploy' if re.search(r'\bhub\b', on, re.IGNORECASE) else 'waiting on deploy') + _deploy_target(row, urls, on)
    elif primary := re.match(r'(?:producer\s+)?card\s+(t_[0-9a-f]+)\b', on, re.IGNORECASE):
        phrase = 'waiting on an update' if primary[1] == row.get('id') else 'waiting on parent card'
    elif re.search(r'\bt_[0-9a-f]+\b|\blocal:|\bPID\s*\d+|\S+\.service\b', on, re.IGNORECASE):
        phrase = 'waiting on external work' if re.match(r'external\b', on, re.IGNORECASE) else 'waiting on agent work'
    else:
        body = flat(_HASHY.sub('', _URL.sub('', on)))
        body = re.sub(r'\s+(?:for|and|/|·)\s*$', '', re.sub(r'\s{2,}', ' ', body)).strip()
        if len(body) > WAIT_MAX:
            body = body[:WAIT_MAX - 1].rstrip() + '…'
        phrase = f'waiting on {body}' if body else 'waiting'
    return {'text': phrase + age, 'raw': on, 'urls': urls[:1], **({'kind': kind, 'eta': eta} if kind else {}),
            **({'prerequisite': recorded['reason']} if recorded['reason'] else {}),
            **({'next_actor': recorded['actor']} if recorded['actor'] else {})}


def wait_target(row, bundle, detail):
    """Resolve the named dependency from already-hydrated evidence, never a new read."""
    if row.get('status') not in ('scheduled', 'todo', 'blocked', 'triage'):
        return None
    on = text(obj(row.get('wait')).get('waiting_on'))
    # A clock, CI, deploy or release-authority annotation is not a parent wait.
    if on and not (re.match(r'(?:producer\s+)?card\b', on, re.IGNORECASE) or
                   re.match(r'external\b', on, re.IGNORECASE) or 'did not publish' in on):
        return None
    named = re.findall(r'\bt_[0-9a-f]+\b', on)
    graph_refs = [obj(row.get(k)) for k in ('blocked_upstream', 'upstream') if obj(row.get(k)).get('id')]
    if named:
        # The published park owns its primary identity, including self-probes.
        # Graph ancestry is independent of that park and must never replace it.
        if named[0] == row.get('id'):
            return None
        refs = [next((ref for ref in graph_refs if ref.get('id') == named[0]), {'id': named[0]})]
    else:
        # Only absent/unpublished or explicitly parent-only waits use ancestry.
        if on and not ('did not publish' in on or re.fullmatch(r'(?:producer\s+)?card(?:\s+parent)?', on, re.IGNORECASE)):
            return None
        refs = graph_refs
    for ref in refs[:1]:
        cid = text(ref.get('id'))
        if not cid or cid == row.get('id'):
            continue
        if bundle.get('qualified_cards'):
            return _qualified_target(ref, bundle, detail)
        linked = next((t for t in detail.get('link_tasks') or [] if isinstance(t, dict) and t.get('id') == cid), {})
        rec = owned_card({**linked, **ref}, bundle)
        hydration = obj(rec.get('detail'))
        task = obj(hydration.get('task'))
        dep = {**linked, **task, **ref}
        if not dep.get('title'):
            continue
        dep['board'] = dep.get('board') or rec.get('board') or row.get('board') or 'default'
        owner = hydration.get('owner')
        dep['gateway'] = (dep.get('home_gateway') or dep.get('gateway') or
                          (owner if isinstance(owner, str) else None) or
                          (bundle.get('gateway') if hydration.get('source') == 'live' else None))
        dep['profile'] = dep.get('profile') or rec.get('profile') or row.get('profile') or bundle.get('profile')
        if dep.get('gateway') and dep.get('profile'):
            return dep
    return None


def _qualified_target(ref, bundle, detail):
    """A bare primary ID may select one hydrated owner, never the first of several."""
    candidates = list(detail.get('qualified_parents') or [])
    # An explicitly qualified primary need not be a graph parent.
    if all(ref.get(field) for field in ('gateway', 'profile', 'board')):
        task = obj(obj(owned_card(ref, bundle).get('detail')).get('task'))
        if task:
            candidates.append(task)
    matches = {}
    for task in candidates:
        if task.get('id') != ref.get('id'):
            continue
        if any(ref.get(field) and ref[field] != task.get(field) for field in ('gateway', 'profile', 'board')):
            continue
        if task.get('title') and all(task.get(field) for field in ('gateway', 'profile', 'board')):
            matches[key(task)] = task
    return dict(next(iter(matches.values()))) if len(matches) == 1 else None


def wait_parents(dep, bundle, *, primary=True):
    """Hydrated next hops shared by the wait label and outline; no source reads."""
    # Reducer rows already crossed the listed-coordinate boundary. Rechecking
    # their presentation defaults would discard accepted legacy dependencies.
    hydration = obj(dep['_accepted_detail'] if '_accepted_detail' in dep else
                    owned_card(dep, bundle).get('detail'))
    if primary and text(obj(dep.get('wait')).get('waiting_on')):
        primary = wait_target(dep, bundle, hydration)
        return [primary] if primary else []
    if bundle.get('qualified_cards'):
        return sorted((dict(parent) for parent in hydration.get('qualified_parents') or []
                       if parent.get('title') and parent.get('status') not in TERMINAL), key=key)
    parents = obj(hydration.get('links')).get('parents') or []
    if not parents:
        primary = wait_target(dep, bundle, hydration)
        return [primary] if primary else []
    linked = {t.get('id'): t for t in hydration.get('link_tasks') or [] if isinstance(t, dict)}
    result = []
    for pid in parents:
        rec = owned_card({'id': pid, **obj(linked.get(pid))}, bundle)
        detail = obj(rec.get('detail'))
        task = {**obj(linked.get(pid)), **obj(detail.get('task'))}
        if not task.get('title') or task.get('status') in TERMINAL:
            continue
        owner = detail.get('owner')
        task.update(id=pid, board=task.get('board') or rec.get('board') or dep.get('board'),
                    gateway=task.get('home_gateway') or task.get('gateway') or
                    (owner if isinstance(owner, str) else None) or
                    (bundle.get('gateway') if detail.get('source') == 'live' else None),
                    profile=task.get('profile') or rec.get('profile') or dep.get('profile'))
        if task.get('gateway') and task.get('profile'):
            result.append(task)
    return sorted(result, key=key)


def wait_leaf(dependency, bundle):
    """Deepest unfinished hydrated parent; bounded, cycle-safe, and deterministic on ties."""
    best, best_depth = dependency, 0
    pending = [(dependency, 0, frozenset())]
    for _ in range(80):
        if not pending:
            break
        dep, depth, visited = pending.pop(0)
        identity = (dep.get('gateway'), dep.get('profile'), dep.get('board'), dep.get('id'))
        if identity in visited or dep.get('status') in TERMINAL:
            continue
        if depth > best_depth:
            best, best_depth = dep, depth
        pending.extend((task, depth + 1, visited | {identity}) for task in wait_parents(dep, bundle))
    return best


def owned_card(row, bundle):
    """Reject contradictory owner coordinates before using id-keyed hydration.

    Older snapshots omit coordinates; keep that compatibility, but never let a
    known foreign gateway/board/profile lend its wait or event history to a row.
    """
    identity = key(row) if bundle.get('qualified_cards') else str(row.get('id'))
    rec = obj(obj(bundle.get('cards')).get(identity))
    detail = obj(rec.get('detail'))
    task = obj(detail.get('task'))
    owner = detail.get('owner')
    gateway = (task.get('home_gateway') or task.get('gateway') or
               (owner if isinstance(owner, str) else None) or
               (bundle.get('gateway') if detail.get('source') == 'live' else None))
    aliases = {bundle.get('gateway'), *(bundle.get('gateway_aliases') or [])} - {None, ''}
    coordinates = {'gateway': gateway, 'board': task.get('board') or rec.get('board'),
                   'profile': task.get('profile') or rec.get('profile') or bundle.get('profile')}
    for field, value in coordinates.items():
        actual = row.get(field)
        if actual and value and actual != value:
            if field == 'gateway' and actual in aliases and value in aliases:
                continue
            return {}
    return rec


def card_events(row, bundle):
    """Listed/accepted history survives presentation-only serving defaults."""
    if 'events' in row:
        return row['events'] or []
    return obj(owned_card(row, bundle).get('detail')).get('events') or []


def wait_reason(row, bundle):
    """Only the current wait's owner text, never an older ask on running work."""
    if row.get('status') not in ('scheduled', 'blocked', 'triage', 'todo'):
        return ''
    for event in reversed(card_events(row, bundle)):
        if not isinstance(event, dict):
            continue
        kind, payload = event.get('kind'), obj(event.get('payload'))
        if kind == 'decision_retained':
            disposition = obj(payload.get('disposition'))
            return flat(obj(payload.get('next_action')).get('instruction') or disposition.get('next_step') or disposition.get('summary'))
        if kind == 'spend_budget_triaged':
            return flat(payload.get('reason')) or 'the stage allowance needs review'
        if kind == 'decision_requested':
            return 'asks origin: ' + flat(payload.get('why') or payload.get('reason'))
        if kind in ('scheduled', 'continued', 'blocked'):
            awaiting = obj(payload.get('awaiting'))
            reason = flat(awaiting.get('why') or payload.get('reason') or payload.get('checkpoint'))
            return ('asks origin: ' if awaiting.get('kind') == 'chat' else '') + reason
        if kind in ('claimed', 'unblocked', 'completed', 'archived'):
            break
    return flat(row.get('block_reason')) if row.get('status') in ('blocked', 'triage') else ''


def wait_phrase(row, now):
    return wait_info(row, now)['text']


def agent_hold(row, bundle):
    """Administrative custody, not a human ask or permission to resume execution."""
    if row.get('status') not in ('triage', 'blocked') or row.get('stale') or human_owned(row):
        return False
    if row.get('status') == 'triage':
        return True
    for event in reversed(card_events(row, bundle)):
        if not isinstance(event, dict):
            continue
        if event.get('kind') in ('decision_retained', 'spend_budget_triaged', 'decision_requested'):
            return True
        if event.get('kind') in ('claimed', 'unblocked', 'completed', 'archived', 'blocked', 'scheduled', 'continued'):
            break
    return False


def human_owned(row):
    """Use the shared attention contract only for readable card snapshots."""
    # Partial source coverage is panel-local evidence: an old mirror ask cannot
    # become current merely because core can still validate its stored request.
    if row.get('stale') or row.get('partial_source_unknown') or row.get('resolution'):
        return False
    try:
        from hermes_cli.kanban_open_asks import needs_you
    except ImportError:
        # Core-free public fixtures and rolling older installs only. Keep their
        # legacy adapter until the companion core provides the shared predicate.
        return _legacy_human_owned(row)
    return needs_you(row)


def _legacy_human_owned(row):
    """Compatibility for cores predating the shared attention contract."""
    state = row.get('status')
    if state in TERMINAL or row.get('stale') or row.get('partial_source_unknown'):
        return False
    wait = obj(row.get('wait'))
    if wait.get('wait_state'):
        return wait['wait_state'] == 'human'
    hr = obj(row.get('human_request'))
    if state == 'scheduled':
        return bool(obj(row.get('wakes')).get('blocks_for_human') and hr.get('action'))
    try:
        from hermes_cli.kanban_open_asks import card_is_open_human_ask
    except ImportError:
        # Portable/core-free fixtures retain the narrow validated shape. Production
        # always consumes core's predicate, never a second block-kind authority.
        return state in ('blocked', 'triage') and bool(hr.get('action') and hr.get('why_human') and hr.get('interaction')) and row.get('block_kind') not in ('dependency', 'time', 'transient', 'assignment')
    return card_is_open_human_ask(state, row.get('block_kind'), hr)


def triage_clock(row, bundle):
    """Use core's lifecycle policy, including detached local/replica evidence."""
    detail = obj(owned_card(row, bundle).get('detail'))
    task = obj(detail.get('task'))
    return {**row, **({'events': detail['events']} if 'events' in detail else {}),
            **({'triage_entered_at': task['triage_entered_at']} if 'triage_entered_at' in task else {})}


def triage_entry(row, bundle):
    try:
        from hermes_cli.kanban_triage_attention import current_entry
    except ImportError:
        return None  # older core: explicitly unknown, never a second lifecycle policy
    return current_entry(triage_clock(row, bundle))


def triage_overdue(row, bundle, now):
    try:
        from hermes_cli.kanban_triage_attention import overdue
    except ImportError:
        return False
    return overdue(triage_clock(row, bundle), now=now)


def triage_deadlines(bundle, now):
    """Next overdue-triage crossings the held model has not painted yet (detached evidence only)."""
    return [at for entered, at in triage_clocks(bundle) if entered <= now]


def triage_clocks(bundle):
    """``(entered, crossing)`` for each shown card whose overdue-triage crossing is not yet painted.

    Keys use the reducer's own serving-gateway identity (``serving_row``), so a local row that the model has
    already painted overdue is covered and a crossed deadline never re-arms the feed's wake. Only cards the
    model shows (ordinary rows and dependency/shared-blocker groups) can change presentation. The result
    depends on the bundle alone (a future entry is filtered by the caller's clock), so the feed derives it
    once per held bundle instead of on every idle wait.
    """
    try:
        from hermes_cli.kanban_triage_attention import next_transition
    except ImportError:
        return []
    result = obj(bundle.get('model'))
    shown = {v['key']: v for views in obj(result.get('sections')).values() for v in views or ()
             if isinstance(v, dict) and v.get('key')}
    groups = {g['key']: g for g in result.get('groups') or () if isinstance(g, dict) and g.get('key')}

    def pending(view):
        return (view is not None and view.get('section') != 'needs_you'
                and view.get('attention') != 'triage_overdue')
    needs_you = {v['key'] for v in obj(result.get('sections')).get('needs_you') or () if isinstance(v, dict)}
    clocks = []
    for raw in bundle.get('tasks') or ():
        if isinstance(raw, dict) and raw.get('id'):
            row = serving_row(raw, bundle)
            if key(row) not in needs_you and pending(shown.get(key(row))):
                clocks.append(serving_row(triage_clock(raw, bundle), bundle))
    for group in groups.values():
        if group.get('status') == 'triage' and pending(group):
            clocks.append(triage_clock(group, bundle))
    return [(entered, at) for row in clocks if (entered := triage_entry(row, {})) is not None
            if (at := next_transition(row, now=entered)) is not None]


def triage_deadline(bundle, now):
    return min(triage_deadlines(bundle, now), default=None)


def triage_label(row, bundle, now, *, wire=False):
    entered = triage_entry(row, bundle)
    known = entered is not None and entered <= now
    age = (relative(entered, 'elapsed') if wire else short_dur(now - entered)) if known else 'entry time unavailable'
    return 'in triage · ' + age


def held_cause(row, bundle):
    for event in reversed(card_events(row, bundle)):
        if not isinstance(event, dict):
            continue
        payload = obj(event.get('payload'))
        if event.get('kind') == 'decision_retained':
            return {'scope_stopped': 'scope stopped', 'decision_pending': 'decision held',
                    'capability_unavailable': 'capability unavailable'}.get(text(obj(payload.get('disposition')).get('reason')), 'decision held')
        if event.get('kind') == 'spend_budget_triaged':
            return 'scope stopped' if payload.get('cause') == 'scope_stopped' else 'run cap used up' if payload.get('limit') == 'runs' else 'spend budget held'
        if event.get('kind') in ('claimed', 'unblocked', 'completed', 'archived'):
            break
    return ''


SPEND_ESCALATION_S = 1800
_REVIEW_PHASE = {'spend_review_queued': 'reviewing', 'spend_review_started': 'reviewing',
                 'spend_review_escalated': 'escalated'}


_REVIEW_ENDS = ('spend_budget_triaged', 'spend_review_granted', 'claimed', 'unblocked', 'completed', 'archived',
                'decision_retained', 'decision_requested', 'blocked', 'scheduled', 'continued')


def spend_review(row, bundle):
    """The current spend stop's review (core ``kanban_spend_reviewer``): `{phase, at, reason}` or None.

    `reviewing` while the reviewer judges the stop; `escalated` once it handed the stop to the owner. A later
    owner decision (`decision_retained`, ...) ends it. A routing notice after a queued or running review means the
    reviewer was turned off and the stop went to its usual owner: no review then."""
    routed = False
    for event in reversed(card_events(row, bundle)):
        if not isinstance(event, dict):
            continue
        kind = event.get('kind')
        if kind == 'spend_budget_decision_ready':
            routed = True
        elif kind in _REVIEW_PHASE:
            if routed and _REVIEW_PHASE[kind] == 'reviewing':
                return None
            value = event.get('created_at')
            return {'phase': _REVIEW_PHASE[kind], 'at': seconds(value) if type(value) in (int, float) else 0,
                    'reason': _row_reason(obj(event.get('payload')).get('reason'))}
        elif kind in _REVIEW_ENDS:
            return None
    return None


def _row_reason(value):
    """A producer's reason fit for a row line: no URL or hash, at most WAIT_MAX characters."""
    reason = flat(re.sub(r'https?://\S+|\b[0-9a-f]{12,64}\b', '', text(value)))
    return reason[:WAIT_MAX - 1].rstrip() + '…' if len(reason) > WAIT_MAX else reason


def spend_escalation_overdue(row, bundle, now):
    """An escalated stop nobody decided for SPEND_ESCALATION_S: the owner is not paying attention."""
    if row.get('stale') or row.get('partial_source_unknown'):
        return False  # unreadable evidence never turns a card red
    review = spend_review(row, bundle)
    return bool(review and review['phase'] == 'escalated' and 0 < review['at'] <= now - SPEND_ESCALATION_S)


def spend_overdue_text(row, bundle, now, *, wire=False):
    review = spend_review(row, bundle) or {}
    age = relative(review.get('at'), 'elapsed') if wire else short_dur(now - (review.get('at') or now))
    reason = review.get('reason') or 'no reason recorded'
    return f'out of budget · the reviewer escalated {age} ago and the owner has not decided yet: {reason}'


def agent_hold_text(row, bundle):
    record = owned_card(row, bundle)
    diagnostic = obj(obj(record.get('detail')).get('actionability'))
    # Queue diagnosis is independent of executor liveness on a PRIMARY mirror.
    # Read the hydrated board-qualified contract, not a guessed default-board
    # event or a block_kind alone; retain execution uncertainty at the caller.
    owner = obj(diagnostic.get('owner'))
    refs = owner.get('refs')
    if (row.get('block_kind') == 'lane_gate' and diagnostic.get('version') == 1
            and owner.get('kind') == 'assignee' and diagnostic.get('action') == 'wait_for_lane_admission'
            and diagnostic.get('task_id') == row.get('id') and diagnostic.get('status') == row.get('status')
            and record.get('board') == row.get('board') and not row.get('stale')
            and not row.get('partial_source_unknown') and isinstance(refs, list)
            and refs and all(isinstance(ref, str) and ref for ref in refs)):
        tenant = obj(obj(record.get('detail')).get('task')).get('tenant')
        lane = tenant.capitalize() + ' ' if isinstance(tenant, str) and re.fullmatch(r'[a-z][a-z0-9_-]{0,59}', tenant) else ''
        return 'waiting for ' + lane + 'lane admission (' + flat(', '.join(refs))[:100] + ')'
    wait = obj(row.get('wait'))
    if wait.get('next_actor') and wait.get('next_action') and wait.get('waiting_on'):
        # Preserve the authoritative wait producer's actor/action. A coordinating
        # chat turn does not establish that its own agent owns this recovery.
        return 'waiting on ' + flat(wait['waiting_on']) + ' · next: ' + flat(wait['next_action'])
    authority = obj(obj(obj(row.get('wait')).get('contained')).get('authority'))
    if authority.get('id'):
        task = obj(obj(owned_card(authority, bundle).get('detail')).get('task'))
        name = clean(task.get('title')) or authority['id']
        status = task.get('status') or authority.get('status') or 'status unknown'
        return f'waiting on the release-authority agent: {name} ({status})'
    reason = wait_reason(row, bundle) or 'review the held scope and choose the next step'
    reason = re.sub(r'^Administering owner(?: chat [\w-]+)?:\s*', '', reason, flags=re.IGNORECASE)
    reason = flat(re.sub(r'https?://\S+|\b[0-9a-f]{12,64}\b', '', reason))
    if len(reason) > WAIT_MAX:
        reason = reason[:WAIT_MAX - 1].rstrip() + '…'
    review = spend_review(row, bundle)
    if review and review['phase'] == 'reviewing':
        return 'out of budget · the spend reviewer is deciding now'
    cause = held_cause(row, bundle)
    if review:
        return ((cause + ' · ' if cause else '') +
                f"reviewer escalated: {review['reason'] or reason} · waiting on this chat's agent to decide")
    if not wait_reason(row, bundle) and not cause:
        return 'blocked · execution reason unknown · next actor/action not published'
    return (cause + ' · ' if cause else '') + "waiting on this chat's agent to decide: " + reason


def ask(row, request=None):
    request = request or {}
    hr = obj(row.get('human_request'))
    step = text(obj(row.get('wait')).get('owner_step'))
    if not hr and not request and step:
        # Compatibility attention for a hidden physical wait, not a new consent request.
        # Pure/keyed by the card: no request is posted again on each probe tick.
        hr = {'action': step, 'why_human': 'Only you can: confirm device access or correct this wait.',
              'scope': 'The card was scheduled on device availability without a visible owner step.'}
    scope = obj(request.get('scope'))
    if not hr:
        markdown = text(scope.get('markdown'))
        why = re.search(r'(?:^|\n)(Tried:[\s\S]*?)(?=\n\s*\n|\n\s*Situation:|$)', markdown, re.IGNORECASE)
        hr = {'action': request.get('title'), 'scope': markdown, 'choices': request.get('choices') or [],
              'why_human': why[1] if why else ''}
    # Canonical choices control ordering/IDs; descriptions remain joined by their OWN letters.
    if request.get('choices'):
        hr = {**hr, 'choices': request['choices']}
    parsed = parse_brief(hr)
    out = row_view(row, 'card' if row.get('id') else 'question')
    if not row.get('id'):
        out['key'] = 'question:' + ':'.join(str(obj(request.get('owner')).get(k) or '') for k in ('gatewayId', 'profile', 'storedSessionId')) + ':' + str(request.get('requestId') or '')
    action = text(hr.get('action'))
    title = re.split(r'\b(?:unblock|yes)\s*(?:\([^)]*\))?\s*=', action, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    out.update(source='card' if row.get('id') else 'question', id=row.get('id') or request.get('requestId'),
               title=clean(title or request.get('title')) or 'The exact step isn’t shown here.',
               situation=parsed['situation'], only_you=parsed['only_you'], options=[],
               details=[s for s in (parsed.get('tried'), text(hr.get('evidence')), text(hr.get('scope'))) if s])
    choices = request.get('choices') or hr.get('choices') or []
    for i, option in enumerate(parsed['options']):
        choice = choices[i] if i < len(choices) else {}
        recommended = option['letter'] == parsed['recommend_letter']
        out['options'].append({**option, 'recommended': recommended,
                               'reason': parsed['reason'] if recommended else '',
                               'choice_id': choice.get('id') if request else None})
    if request.get('state') == 'needs_context':
        # An approval asked without a written plan: user-steps offers only "Request changes" (a text reply), and
        # nothing can be approved. Drawing that lone revise choice as "A · Request changes / Choose A" under an
        # "Approve ..." title read as a one-button approve/reject card. Show no choices and say what is missing.
        out['options'] = []
        parsed = {**parsed, 'recommend_letter': '', 'reason': ''}
        out['situation'] = ('The agent asked for your approval but posted no plan, so there is nothing to approve '
                            'yet. Ask it for the plan in the chat, or ignore this if the work no longer needs it.')
    out['recommend_letter'], out['reason'] = parsed['recommend_letter'], parsed['reason']
    out['request_id'] = request.get('requestId')
    out['request_revision'] = request.get('revision')
    if request:
        # The Desktop no longer renders a second full request. Preserve every
        # consent boundary in the single model, including card-backed requests
        # whose human_request.scope differs from the canonical plan.
        full_scope = text(scope.get('markdown'))
        if full_scope and full_scope not in out['details']:
            out['details'].append(full_scope)
        for limit in request.get('limits') or []:
            limit = obj(limit)
            flag = limit.get('permissionRequired')
            out['details'].append('Limit: ' + text(limit.get('key')) + ': ' + str(limit.get('value', '')) + (
                ' · permission: granted if you approve' if flag is True else
                ' · permissionRequired: ' + json.dumps(flag, ensure_ascii=False)))
        for exclusion in request.get('exclusions') or []:
            out['details'].append('Not included: ' + text(exclusion))
        for effect, outcome in obj(request.get('outcomes')).items():
            if text(outcome):
                out['details'].append(str(effect) + ': ' + text(outcome))
        for choice in choices:
            if text(obj(choice).get('explain')):
                out['details'].append(text(choice.get('label')) + ': ' + text(choice.get('explain')))
        out['gateway'] = obj(request.get('owner')).get('gatewayId') or out['gateway']
        out['actions'].append({'kind': 'decide', 'label': 'Answer', 'request_id': request['requestId'],
                               'revision': request.get('revision'), 'owner': request.get('owner'),
                               'admission': {'state': request.get('state'), 'resolved': bool(request.get('resolution')),
                                             'scope_complete': scope.get('complete') is True and bool(full_scope.strip()),
                                             'choices': [{k: obj(c).get(k) for k in ('id', 'effect', 'label')} for c in choices]}})
    return out


def _aliases(request):
    return [a for a in [*(request.get('aliases') or []), *(obj(request.get('scope')).get('sourceRefs') or [])]
            if isinstance(a, dict) and a.get('type') == 'kanban']


def _matches(row, alias, same_gateway=()):
    """`same_gateway`: other names of the serving gateway (its `install:<id>` owner id). user-steps
    stamps local card refs with the install id while board rows carry the hub gateway name; without
    this the card and its own mirrored request both show as separate asks."""
    def gw(value):
        return 'self' if value and value in same_gateway else value
    return str(alias.get('id')) == str(row.get('id')) and all(
        bool(row.get(field)) and (gw(row[field]) if field == 'gateway' else row[field]) == (gw(alias.get(other)) if field == 'gateway' else alias.get(other))
        for field, other in (('gateway', 'gatewayId'), ('profile', 'profile'), ('board', 'board')))


def _parked(row, on):
    state = row.get('status')
    up = obj(row.get('upstream'))
    unpublished = not on or 'did not publish' in on
    if not unpublished:
        return on
    if up.get('id'):
        return 'waiting on parent card'
    return f'{state or "status unknown"} · execution reason unknown'


def diagnostic(row, now):
    """A task-scoped diagnostic is independent of an execution generation.

    The acquisition path owns writer authentication. Selection here must never
    infer execution identity or turn a machine restriction into fleet authority.
    """
    try:
        from hermes_cli.kanban_nonrunning_reason import select
    except ImportError:
        return None  # older core; no invented reason or execution identity
    return select(row.get('execution_observations'), row, now=now)


def _ready(row, detail, now, *, wire=False):
    # The board publishes the admission cause. Never replace lane/quota holds with capacity wording.
    note = flat(detail.get('queue_note') or detail.get('capacity_note') or row.get('queue_reason'))
    if row.get('block_kind') == 'lane_gate' or 'lane_gate' in note:
        return 'ready · Waiting for admission to lane'
    if note:
        return f'ready · {note}'
    # Ready is a stored lane, not evidence that worker capacity is the cause.
    # Also used by stale-replica and older-core paths without a diagnostic selector.
    return 'ready · execution reason unknown'


def route_model(row, detail):
    """The model a run was routed to, from the card's own events, when the run row carries none.

    `run_route` (what the dispatcher chose) beats `model_tier` (what the tier policy proposed); only the
    current run's events count, else the newest ones when the run id is unknown."""
    events = [e for e in detail.get('events') or [] if isinstance(e, dict) and e.get('kind') in ('run_route', 'model_tier')
              and text(obj(e.get('payload')).get('model'))]
    run = row.get('current_run_id')
    if run is not None:
        events = [e for e in events if e.get('run_id') == run]
    for kind in ('run_route', 'model_tier'):
        picked = [e for e in events if e['kind'] == kind]
        if picked:
            return text(obj(max(picked, key=lambda e: number(e.get('id')))['payload']).get('model'))
    return ''


def decision_text(request, now, *, wire=False):
    """One status line for an answered ask whose delivery has not been confirmed: `Done · delivers when this turn ends`."""
    if obj(request.get('delivery')).get('state') == 'delivering':
        return text(request['delivery'].get('text')) or 'Delivering…'
    resolution = obj(request.get('resolution'))
    choice = next((c for c in request.get('choices') or [] if isinstance(c, dict) and c.get('id') == resolution.get('choiceId')), {})
    label = clean(re.sub(r'\s*\(recommended\)\s*$', '', text(choice.get('label')), flags=re.IGNORECASE)) or 'Answered'
    at = decision_recorded_at(request)
    # A decision that sat undelivered for long is no longer "waiting for the turn to end": say so.
    return f'{label} · not delivered yet, recorded {relative(at, "ago") if wire else ago(at, now)}' if at and now - at > RECORDED_STALE_S else f'{label} · delivers when this turn ends'


def decision_recorded_at(request):
    """Shared timestamp for wording and its semantic deadline; no implicit clock."""
    try:
        return datetime.fromisoformat(text(obj(request.get('resolution')).get('recordedAt'))).timestamp()
    except ValueError:
        return 0


def recorded(request):
    """Answered but not yet delivered: the decision queue keeps the request open until delivery is confirmed."""
    return bool(obj(request.get('resolution'))) and (request.get('state') in ('open', 'needs_context')
            or obj(request.get('delivery')).get('state') == 'delivering')


RECORDED_STALE_S = 900
def header_label(state, status):
    """Backend wording for the reason, never collapse unavailable evidence into a failed turn."""
    reason = obj(status).get('reason')
    codes = obj(obj(status).get('presentation')).get('reason_codes') or []
    if reason == 'source_unknown' or 'linked_status_unknown' in codes:
        sources = obj(obj(status).get('coverage')).get('reasons') or []
        return "status unknown · couldn't read linked cards" if any(r.startswith('cards:') for r in sources) else 'status unknown · source unavailable'
    if state == 'unresolved':
        return {'interrupted': 'interrupted', 'empty': 'not started', 'turn_failed': 'turn failed',
                'linked_work_unsuccessful': 'linked work needs attention', 'turn_unsettled': 'turn outcome unknown',
                'notice_tail': 'reply pending'}.get(reason, 'status unknown')
    if state == 'running' and 'own_turn_active' in codes:
        return 'chat active · task execution shown below'
    return state.replace('needs-you', 'needs you')


