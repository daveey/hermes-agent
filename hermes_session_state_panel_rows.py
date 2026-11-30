"""Card classification ported from session-panel, with explicit snapshot inputs."""
from hermes_session_state_panel_helpers import (
    ACTIVE,
    DELIVERY_KINDS,
    HISTORICAL_DELIVERY_S,
    PRODUCER_GAPS,
    STUCK_S,
    TERMINAL,
    WAIT_MAX,
    _aliases,
    _drop_park,
    _matches,
    _parked,
    _ready,
    _relative,
    _withdraw_wait,
    agent_hold,
    agent_hold_text,
    ago,
    ask,
    clean,
    clock_line,
    diagnostic,
    failures_text,
    flat,
    human_owned,
    key,
    number,
    obj,
    observation,
    owned_card,
    pacific,
    re,
    recorded,
    relative,
    route_model,
    row_view,
    run_meta,
    serving_row,
    short_dur,
    spend_escalation_overdue,
    spend_overdue_text,
    target,
    text,
    triage_label,
    triage_overdue,
    wait_info,
    wait_leaf,
    wait_parents,
    wait_reason,
    wait_target,
)

def classify_row(raw, *, bundle, now, requests, projector, wire, sections, rows_by_key, diagnostic_rows, dependency_prefixes, human_dependency_waits, used, seen, same_gateway, live_request, read_at):
    classifier = CardClassifier(raw, bundle, now, requests, projector, wire, sections, rows_by_key, diagnostic_rows, dependency_prefixes, human_dependency_waits, used, seen, same_gateway, live_request, read_at)
    classifier.classify()


class CardClassifier:
    """One card, reduced through ordered snapshot-only classification stages."""

    def __init__(self, raw, bundle, now, requests, projector, wire, sections, rows_by_key, diagnostic_rows, dependency_prefixes, human_dependency_waits, used, seen, same_gateway, live_request, read_at):
        self.raw = raw
        self.bundle = bundle
        self.now = now
        self.requests = requests
        self.projector = projector
        self.wire = wire
        self.sections = sections
        self.rows_by_key = rows_by_key
        self.diagnostic_rows = diagnostic_rows
        self.dependency_prefixes = dependency_prefixes
        self.human_dependency_waits = human_dependency_waits
        self.used = used
        self.seen = seen
        self.same_gateway = same_gateway
        self.live_request = live_request
        self.read_at = read_at

    def classify(self):
        if self.prepare():
            return
        if self.resolved() or self.current_release_offer():
            return
        self.dependencies()
        self.wait_presentation()
        if self.historical() or self.human_request() or self.producer() or self.admission():
            return
        self.execution()

    def current_release_offer(self):
        """Request custody and board execution freshness are independent.

        The read-only provider has rechecked this exact canonical binding against
        its home board. Preserve its original owner/revision and executor even
        when the execution snapshot is unavailable; raw human_request is never
        enough. Submission still revalidates the bound offer on its home.
        """
        # Closure-only rows are hidden after classification. Do not consume an
        # offer there: the unlinked-question path must retain its decision action.
        if not any(key(serving_row(root, self.bundle)) == self.k
                   for root in self.bundle.get('tasks') or []):
            return False
        if self.state not in ('blocked', 'triage') and not (
                self.row.get('stale') or self.row.get('partial_source_unknown')):
            return False
        current = next(((i, r) for i, r in enumerate(self.requests)
                        if r.get('release_binding_current') is True
                        and r.get('state') == 'open' and not r.get('resolution')
                        and any(_matches(self.row, a, self.same_gateway) for a in _aliases(r))), None)
        if current is None:
            return False
        self.used.add(current[0])
        self.sections['needs_you'].append(ask(self.row, current[1]))
        return True

    def resolved(self):
        resolution = self.row.get('resolution')
        if not resolution:
            return False
        self.used.update(i for i, r in enumerate(self.requests)
                         if r.get('requestId') == resolution.get('request_id')
                         and any(_matches(self.row, a, self.same_gateway) for a in _aliases(r)))
        label = resolution.get('label') or resolution.get('action') or 'resolved'
        at = number(resolution.get('at'))
        when = relative(at, 'ago') if self.wire else ago(at, self.now)
        self.v.update(detail=f'unblocked by you · {label} · {when}',
                      resolution=resolution, wait_kind='agent')
        self.sections['waiting'].append(self.v)
        return True

    def prepare(self):
        if not isinstance(self.raw, dict) or not self.raw.get('id'):
            return True
        rec = owned_card(self.raw, self.bundle)
        self.row = serving_row(self.raw, self.bundle)
        diagnostic_row = dict(self.row)
        self.detail = obj(rec.get('detail'))
        self.row = {**obj(self.detail.get('task')), **({'events': self.detail['events']} if 'events' in self.detail else {}), **self.row, '_accepted_detail': self.detail}
        if self.row.get('status') in ('running', 'review') and (not self.row.get('run_model')):
            self.row['run_model'] = route_model(self.row, self.detail)
        self.k = key(self.row)
        if self.k in self.seen:
            return True
        self.rows_by_key[self.k] = self.row
        self.diagnostic_rows[self.k] = diagnostic_row
        self.state = self.row.get('status')
        if self.row.get('unfinished') and self.state not in ACTIVE:
            self.state = 'unknown'
        self.row['status'] = self.state
        if self.state in TERMINAL and (not (self.row.get('stale') or self.row.get('partial_source_unknown'))):
            return True
        self.seen.add(self.k)
        self.v = row_view(self.row)
        parent = obj(self.row.get('upstream'))
        if parent.get('id'):
            self.v['details'].append(f"Parent card: {parent['id']} ({parent.get('status') or 'status unknown'})")
        self.progress = number(self.row.get('activity_at')) or number(self.row.get('current_run_started_at'))

    def dependencies(self):
        self.wi = wait_info(self.row, self.now, wire=self.wire)
        self.dependency = wait_target(self.row, self.bundle, self.detail)
        self.dependency = wait_leaf(self.dependency, self.bundle) if self.dependency else None
        if self.state in ('scheduled', 'todo', 'blocked', 'triage') and (not text(obj(self.row.get('wait')).get('waiting_on'))) and obj(self.detail.get('links')).get('parents'):
            leaf = wait_leaf(self.row, self.bundle)
            if leaf.get('id') != self.row['id']:
                self.dependency = leaf
        self.dependency_text = ''
        self.blocker = self.dependency or self.row
        self.dependency_human = bool(self.dependency and (human_owned(self.blocker) or self.live_request(self.blocker)))
        blocker_requests = [r for r in self.requests if self.dependency and any(_matches(self.blocker, a, self.same_gateway) for a in _aliases(r))]
        self.dependency_check = self.dependency_human and (self.live_request(self.blocker) or not blocker_requests)
        human_waits = []
        for parent in wait_parents(self.row, self.bundle, primary=False):
            if not (human_owned(parent) or self.live_request(parent)):
                continue
            matched = [r for r in self.requests if any(_matches(parent, a, self.same_gateway) for a in _aliases(r))]
            check = self.live_request(parent) or not matched
            title = clean(parent['title'])[:WAIT_MAX]
            label = 'your check' if check else text(parent.get('status'))
            human_waits.append((parent, f'waiting on: {title} ({label})'))
        if human_waits:
            self.human_dependency_waits[self.k] = human_waits
        why = '' if self.dependency_human else wait_reason(self.blocker, self.bundle)
        if why:
            self.v['details'].append('Blocking reason: ' + why)
            why = flat(re.sub('https?://\\S+|\\b[0-9a-f]{12,64}\\b', '', why))
            why = why if len(why) <= WAIT_MAX else why[:WAIT_MAX - 1].rstrip() + '…'
        gateway = text(self.blocker.get('gateway'))
        hostname = text(self.blocker.get('hostname'))
        location = f' on {gateway}' + (f' ({hostname})' if hostname else '') if gateway else ''
        if self.state in ('scheduled', 'todo', 'blocked', 'triage') and (not self.dependency) and (why or self.wi['text']):
            canonical = re.match('(?:the clock until|ci\\b|deploy\\b)', text(obj(self.row.get('wait')).get('waiting_on')), re.I)
            base = self.wi['text'] if canonical else why or self.wi['text']
            cap = max(24, WAIT_MAX - len(location))
            if canonical and self.wi.get('clock'):
                self.wi['text'] = clock_line(self.wi['clock'], location)
            else:
                self.wi['text'] = (_relative.clip(base, cap) if self.wire else base if len(base) <= cap else base[:cap - 1].rstrip() + '…') + location
        if self.dependency:
            title = clean(self.dependency['title'])
            title = title if len(title) <= WAIT_MAX else title[:WAIT_MAX - 1].rstrip() + '…'
            since = number(obj(self.row.get('wait')).get('waiting_since'))
            age = f" · {(relative(since, 'elapsed') if self.wire else short_dur(self.now - since))}" if 0 < since <= self.now else ''
            dep_status = text(self.dependency.get('status'))
            dep_label = 'unblocked by you' if self.dependency.get('resolution') else 'your check' if self.dependency_check else triage_label(self.dependency, self.bundle, self.now, wire=self.wire) if dep_status == 'triage' else dep_status
            dep_state = f' ({dep_label})' if dep_label else ''
            dependency_prefix = f'waiting on: {title}{dep_state}{location}'
            self.dependency_prefixes[self.k] = (key(self.dependency), dependency_prefix)
            if self.dependency_human:
                waits = self.human_dependency_waits.setdefault(self.k, [])
                if not any((key(parent) == key(self.dependency) for parent, _ in waits)):
                    waits.append((self.dependency, dependency_prefix))
            self.dependency_text = dependency_prefix + (f' · {why}' if why else '') + age
            self.v['details'].append(f"Blocking card: {self.dependency['id']} ({dep_status or 'status unknown'})")
            if not self.wi['text'].startswith(('waiting on CI', 'waiting on hub deploy', 'waiting on deploy')):
                self.wi['text'] = self.dependency_text
            self.v['actions'].append({'kind': 'open_card', 'role': 'dependency', 'label': 'Open dependency', 'target': target(self.dependency)})

    def wait_presentation(self):
        self.on = self.wi['text']
        if self.wi.get('kind') and (self.wi['kind'] == 'clock' or self.on.startswith(('waiting on CI', 'waiting on hub deploy', 'waiting on deploy'))):
            self.v['wait_kind'] = self.wi['kind']
            self.v['wait_eta'] = self.wi['eta']
        if self.wi['raw'] and self.wi['raw'] != self.on:
            self.v['details'].append(f"Waiting on: {self.wi['raw']}")
        self.park_lines = []
        if self.state in ('scheduled', 'blocked') and (self.wi.get('prerequisite') or self.wi.get('kind') == 'clock'):
            self.park_lines.append(f"Waiting reason: {self.wi.get('prerequisite') or 'unavailable (the park recorded none)'}")
            if self.wi.get('prerequisite'):
                self.v['wait_reason'] = self.wi['prerequisite']
        if self.state in ('scheduled', 'blocked') and (self.wi.get('next_actor') or self.wi.get('kind') == 'clock'):
            if self.wi.get('next_actor'):
                self.v['wait_next_actor'] = self.wi['next_actor']
            self.park_lines.append(f"Next actor: {self.wi.get('next_actor') or 'unknown (the park recorded none)'}")
            if self.wi.get('next_check'):
                self.park_lines.append(f"Next check: {self.wi['next_check']} (when it is looked at again, not what it waits for)")
        self.v['details'].extend(self.park_lines)
        ci = self.wi['text'].startswith('waiting on CI')
        self.v['actions'].extend(({'kind': 'open_url', 'label': 'Open CI' if ci else 'Open link', 'url': u, **({'inline': 'CI'} if ci and i == 0 else {})} for i, u in enumerate(self.wi['urls'])))

    def historical(self):
        if self.state == 'unknown' and self.row.get('reported_status', self.raw.get('status')) in ('done', 'archived', 'done_pending_release'):
            self.v['detail'] = f"reported {self.row.get('reported_status') or 'done'} by {self.row.get('gateway') or 'another gateway'} · not confirmed by its owner"
            self.sections['waiting'].append(self.v)
            return True
        execution_category = self.state in ('running', 'review')
        preserve_wait_category = execution_category or (self.state in ('scheduled', 'blocked', 'triage', 'todo') and obj(self.row.get('wait')).get('wait_state') != 'stalled' and (not spend_escalation_overdue(self.blocker, self.bundle, self.now)) and (not triage_overdue(self.row, self.bundle, self.now)))
        if execution_category and (self.row.get('stale') or self.row.get('partial_source_unknown')):
            self.v['last_wait_kind'] = 'agent'
        synced_row = self.row.get('synced_at')
        replica_row = bool(self.row.get('remote') or self.row.get('source') in ('replica', 'origin-obligation'))
        if self.row.get('stale') and (not self.row.get('partial_source_unknown')) and replica_row and (not human_owned(self.row)) and (self.state in ('scheduled', 'blocked', 'triage', 'review', 'ready', 'todo')) and (type(synced_row) in (int, float)) and (0 <= self.now - synced_row < 8640000000.0):
            gw = self.row.get('gateway') or 'its owner'
            age_s = int(self.now - synced_row)
            queued = self.state == 'todo' and (not self.on) and (not obj(self.row.get('upstream')).get('id'))
            self.v['parked'] = True
            self.v['queued'] = queued
            self.v['evidence_state'] = 'unknown'
            self.v['reason'] = 'source-stale'
            _withdraw_wait(self.v, preserve_category=preserve_wait_category)
            historical = _ready(self.row, self.detail, self.now, wire=self.wire) if self.state == 'ready' else 'not started · execution reason unknown' if queued else _parked(self.row, self.on)
            self.v['detail'] = f'status unknown · last known: {historical}'
            self.v['details'].append('Task source freshness: stale; read current authoritative task state before acting.')
            if age_s <= 300:
                age = relative(synced_row, 'ago') if self.wire else f'{age_s}s ago'
                self.v['detail'] += f' · on {gw} (synced {age})'
            else:
                _drop_park(self.v, self.park_lines)
                age = relative(synced_row, 'elapsed') if self.wire else f'{max(1, age_s // 60)} min'
                self.v['detail'] += f' · as of {pacific(synced_row)}, {gw} not synced for {age}'
                self.v['details'].append('Historical board status: the owner has not synced recently; this does not establish current execution.')
            self.v['details'].append(f"Reported by {gw}'s board; no live run evidence reached this gateway.")
            self.sections['ready' if self.state == 'ready' or queued else 'waiting'].append(self.v)
            return True
        if self.row.get('stale') or self.row.get('partial_source_unknown'):
            # Missing timing detail withdraws live authority, not the observed category.
            prior_kind = obj(self.row.get('wait')).get('wait_kind')
            if preserve_wait_category and prior_kind in ('ci', 'clock', 'deploy', 'card', 'agent'):
                self.v['last_wait_kind'] = prior_kind
            _withdraw_wait(self.v, preserve_category=preserve_wait_category)
            _drop_park(self.v, self.park_lines)
            self.v['evidence_state'] = 'unknown'
            self.v['detail'] = f"status unknown · last known: {self.state or 'unknown'}; waiting for status from {self.row.get('gateway') or 'the card’s owner'}"
            self.v['details'].append('The card could not be re-read. Its owner’s agent acts next; unavailable status is not a request for you.')
            self.sections['waiting'].append(self.v)
            return True

    def human_request(self):
        matches = [(i, r) for i, r in enumerate(self.requests) if any(_matches(self.row, a, self.same_gateway) for a in _aliases(r))]
        live = next(((i, r) for i, r in matches if r.get('state') in ('open', 'needs_context') and (not r.get('resolution'))), None)
        if human_owned(self.row) or (self.state in ('blocked', 'triage') and live):
            if live:
                self.used.add(live[0])
                self.sections['needs_you'].append(ask(self.row, live[1]))
            elif matches:
                self.used.update((i for i, _ in matches))
                answered = next((r for _, r in matches if recorded(r)), None)
                if answered:
                    self.v['detail'] = 'blocked · answered'
                else:
                    self.v['detail'] = f"blocked · request {matches[0][1].get('state') or 'dismissed'}"
                self.sections['waiting'].append(self.v)
            else:
                self.sections['needs_you'].append(ask(self.row))
            return True

    def producer(self):
        wait = obj(self.row.get('wait'))
        look = wait.get('wait_state')
        blocker_wait = wait_info(self.blocker, self.now, wire=self.wire)
        if self.dependency and blocker_wait.get('kind') and (not self.blocker.get('stale')):
            self.v['wait_kind'] = blocker_wait['kind']
            self.on = self.dependency_text + ' · ' + blocker_wait['text']
        elif self.dependency and self.dependency.get('status') in ('running', 'review') and (not self.dependency.get('stale')):
            self.v['wait_kind'] = 'card'
        elif self.dependency_check:
            self.on = self.dependency_text
        elif not self.v.get('wait_kind') and agent_hold(self.blocker, self.bundle):
            self.v['wait_kind'] = 'agent'
            actor = agent_hold_text(self.blocker, self.bundle)
            if spend_escalation_overdue(self.blocker, self.bundle, self.now):
                actor, look = (spend_overdue_text(self.blocker, self.bundle, self.now, wire=self.wire), 'stalled')
            elif look == 'stalled':
                look = 'waiting'
            self.on = self.dependency_text + ' · ' + actor if self.dependency else actor
        upstream = obj(self.row.get('blocked_upstream'))
        if upstream and look != 'stalled':
            contained = obj(upstream.get('contained'))
            self.v['details'].append(f"Parent card: {upstream.get('id')} ({upstream.get('status') or 'status unknown'})")
            if contained:
                self.v['details'].append(f"Release by card: {obj(contained.get('authority')).get('id') or 'unknown'}")
            self.v['detail'] = self.on or ('waiting on contained parent card' if contained else 'waiting on blocked parent card')
            self.sections['waiting'].append(self.v)
            return True
        if look == 'stalled':
            self.v.update(reason='stalled', detail=f"stalled: {self.on or 'agent-owned wait over 2 h'}")
            self.sections['stuck'].append(self.v)
            return True

    def admission(self):
        why = diagnostic(self.row, self.now)
        if self.state == 'ready' and why is not None:
            self.v['non_running_reason'] = why
            self.v['evidence_state'] = 'unknown'
            self.v['details'].append(f"Reason freshness: {why.get('freshness') or 'unknown'}")
            if why.get('observed_at') is not None:
                self.v['details'].append(f"Dispatcher evidence as of {pacific(why['observed_at'])}")
            self.v['details'].append(f"Next actor: {why.get('actor') or 'unknown'}")
            self.v['details'].append(text(why.get('next_action')))
            if why.get('freshness') == 'current':
                blocked = why.get('disposition') == 'blocked'
                self.v.update(reason='admission-blocked' if blocked else 'admission-wait', detail=f"{('blocked' if blocked else 'ready')} · {why['summary']}")
                self.sections['stuck' if blocked else 'ready'].append(self.v)
            else:
                self.v.update(reason='reason-unknown', detail='ready · execution reason unknown')
                self.sections['ready'].append(self.v)
            if not self.wire and self.now > self.read_at + 60:
                age = short_dur(self.now - self.read_at)
                self.v['detail'] += f' · as of {pacific(self.read_at)} (panel data {age} old)'
                self.v['details'].append('Historical board status: the panel data is over 60 seconds old; this does not establish current execution or producer liveness.')
            return True

    def execution(self):
        ev = observation(self.row, self.now, 'card', self.projector)
        unknown = ev.get('state') == 'unknown'
        reason = ev.get('unknown_reason') or 'unknown'
        self.v['evidence_state'] = ev.get('state')
        reported = bool(self.row.get('remote') or self.row.get('source') in ('replica', 'origin-obligation'))
        fresh = 0 <= self.now - self.read_at <= 60
        synced_at = self.row.get('synced_at')
        fresh_sync = type(synced_at) in (int, float) and 0 <= self.now - synced_at <= 300
        if unknown and self.state == 'running' and reported and (reason in PRODUCER_GAPS) and fresh and fresh_sync:
            unknown = False
            self.v.update(evidence_state='reported', reported=True)
        provenance = f"Reported by {self.row.get('gateway') or 'another gateway'}'s board; no live run evidence reached this gateway." if reported else 'Board status; no live run evidence for this card.'
        aged_parked = self.now > self.read_at + 60 and reason in PRODUCER_GAPS
        if unknown and self.state in ('scheduled', 'blocked', 'triage', 'review', 'ready', 'todo') and (fresh or aged_parked):
            self.v['parked'] = True
            queued = self.state == 'todo' and (not self.on) and (not obj(self.row.get('upstream')).get('id'))
            self.v['detail'] = _ready(self.row, self.detail, self.now, wire=self.wire) if self.state == 'ready' else 'not started · execution reason unknown' if queued else _parked(self.row, self.on)
            self.v['details'].append(provenance)
            if aged_parked:
                _drop_park(self.v, self.park_lines)
                if self.now - self.read_at > HISTORICAL_DELIVERY_S or self.v.get('wait_kind') not in DELIVERY_KINDS:
                    _withdraw_wait(self.v)
                age = relative(self.read_at, 'elapsed') if self.wire else short_dur(self.now - self.read_at)
                self.v['detail'] += f' · as of {pacific(self.read_at)} (panel data {age} old)'
                self.v['details'].append('Historical board status: the panel data is over 60 seconds old; this does not establish current execution or producer liveness.')
            self.v['queued'] = queued
            self.sections['ready' if self.state == 'ready' or queued else 'waiting'].append(self.v)
            return True
        if unknown:
            _withdraw_wait(self.v)
            _drop_park(self.v, self.park_lines)
            self.v['detail'] = f"status unknown ({reason.replace('_', ' ')}) · last known: {ev.get('last_known_state') or self.state or 'unknown'}"
            self.sections['waiting'].append(self.v)
            return True
        if self.state == 'running' and self.progress and (self.now - self.progress >= STUCK_S):
            self.v.update(reason='no-progress', last_at=self.progress, detail=f"running, no progress since {pacific(self.progress)} ({(relative(self.progress, 'ago') if self.wire else ago(self.progress, self.now))})" + (f" · last event: {self.row['activity_kind']}" if self.row.get('activity_kind') else '') + (f' · {failures_text(self.row)}' if failures_text(self.row) else ''))
            self.sections['stuck'].append(self.v)
        elif self.state in ('running', 'review'):
            self.v.update(run_meta(self.row, self.state, self.progress, self.now, wire=self.wire))
            if self.v.get('reported'):
                self.v['details'].append(provenance)
            self.sections['running'].append(self.v)
        elif self.state == 'todo' and self.dependency:
            self.v.update(detail=self.on, queued=False)
            self.sections['waiting'].append(self.v)
        elif self.state in ('ready', 'todo'):
            self.v.update(detail=_ready(self.row, self.detail, self.now, wire=self.wire) if self.state == 'ready' else 'not started', queued=self.state == 'todo')
            self.sections['ready'].append(self.v)
        else:
            self.v['detail'] = self.on or self.state or 'status unknown'
            self.sections['waiting'].append(self.v)
