"""Owner-local original accounting, with CAS writes and observation-only reads.

Never infer a model ledger from cumulative session counters. After a failed or
unknown write there is no retry, refreshed CAS replay, or projection fallback.
"""
from __future__ import annotations

from ...conversation.usage import AuxiliaryTaskUsage, BillingRoute, RouteUsage, TokenCounts, UsageTotals, UsageTotalsQuery
from ...core.errors import AuthorityRefusal, CapabilityUnsupported, PersistenceError
import logging
from .._runtime_physical import observation
from .._transport import quote
from .._usage import AuroraUsage
from .._worker_graph_rows import bad
from .original_cells import scalar
from .session_records import _KEYS
from .transaction import CoordinationClient

KEY = ('session_id', 'model', 'billing_provider', 'billing_base_url', 'billing_mode', 'task')
COUNTERS = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens', 'reasoning_tokens', 'api_call_count')
COLUMNS = set(KEY + COUNTERS + ('estimated_cost_usd', 'actual_cost_usd', 'cost_status', 'cost_source', 'first_seen', 'last_seen'))


class UsageCut:
    def __init__(self, ctx):
        value = CoordinationClient(ctx.transport, ctx.coordination_owner).call('runtime/usage/read')
        if (type(value) is not dict or value.keys() != {'sessions', 'session_model_usage'}
                or any(type(rows) is not list or len(rows) > 10000 for rows in value.values())):
            raise bad()
        self.sessions, self.versions = {}, {}
        orders = set()
        for entry in value['sessions']:
            if type(entry) is not dict or entry.keys() != {'record', 'state_version'}:
                raise bad()
            raw, version = entry['record'], entry['state_version']
            if type(raw) is not dict or raw.keys() != _KEYS or type(version) is not int or version < 1:
                raise bad()
            row = {k: scalar(v) for k, v in raw.items()}
            sid, order = row['id'], row['source_row_order']
            if type(sid) is not str or sid in self.sessions or type(order) is not int or order in orders:
                raise bad()
            self.sessions[sid], self.versions[sid] = row, version
            orders.add(order)
        self.ledger = []
        keys, orders = set(), set()
        for entry in value['session_model_usage']:
            if type(entry) is not dict or entry.keys() != {'record', 'source_row_order'}:
                raise bad()
            raw, order = entry['record'], entry['source_row_order']
            if type(raw) is not dict or raw.keys() != COLUMNS or type(order) is not int or order in orders:
                raise bad()
            row = {k: scalar(v) for k, v in raw.items()}
            key = tuple(row[k] for k in KEY)
            if any(type(v) is not str for v in key) or key in keys or row['session_id'] not in self.sessions:
                raise bad()
            keys.add(key)
            orders.add(order)
            self.ledger.append((order, row))
        self.ledger.sort(key=lambda item: item[0])


def write(ctx, session_id, body):
    ctx.require_writable()
    epoch = observation(ctx)['epoch']
    if epoch is None:
        raise AuthorityRefusal('stale_epoch')
    cut = UsageCut(ctx)
    if session_id not in cut.versions:
        if body.get('auxiliary'):
            # The dedicated auxiliary writer never creates a session.
            return
        from ...conversation.sessions import NewSession
        from ...core.identity import SessionId
        from .materialization import create
        # Match the original accounting row-existence guard using the ordinary
        # CREATE/KEEP contract. A deletion after our subsequent cut still fails
        # CAS; a refused or uncertain PUT/usage is never replayed or resurrected.
        create(ctx, NewSession(session_id=SessionId(session_id), source=body.get('source') or 'unknown',
                               model=body.get('model')))
        cut = UsageCut(ctx)
        if session_id not in cut.versions:
            raise AuthorityRefusal('not_found')
    out = ctx.transport.request('POST', f'/v1/sessions/{quote(session_id)}/usage', body={
        **body, 'physical_owner': {**ctx.coordination_owner.wire(), 'epoch': epoch},
        'expected_state_version': cut.versions[session_id],
    }, entity='session', entity_id=str(session_id))
    if (type(out) is not dict or out.get('session_id') != session_id
            or type(out.get('state_version')) is not int
            or out['state_version'] != cut.versions[session_id] + 1):
        raise bad()


class PhysicalUsage(AuroraUsage):
    def __init__(self, ctx):
        super().__init__(ctx)
        from .usage_order import UsageOrder
        self._order = ctx.usage_order if ctx.usage_order is not None else UsageOrder()

    def _flush_for_read(self):
        import asyncio
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return self.flush_usage()
        return self.flush_usage(0.)

    @staticmethod
    def _generation(rows, session_id):
        return sum(1 for row in rows if row['session_id'] == session_id
                   and row['active'] == 0 and row['compacted'] == 1)

    def prompt_cache_generation(self, session_id):
        from .transcript_reads import TranscriptCut
        cut = TranscriptCut(self._ctx, session_id)
        return self._generation(cut.rows, session_id)

    def prompt_cache_clock(self, session_id):
        from ...conversation.usage import PromptCacheClockRecord
        from .transcript_reads import TranscriptCut
        self._flush_for_read()
        cut = TranscriptCut(self._ctx, session_id)
        row = cut.sessions.get(session_id)
        if row is None:
            return None
        last = None
        if (row['cache_read_tokens'] or 0) + (row['cache_write_tokens'] or 0) > 0:
            timestamps = [r['timestamp'] for r in cut.rows if r['session_id'] == session_id
                          and r['role'] == 'assistant' and r['active'] == 1 and r['timestamp'] is not None]
            from .original_compression import _order
            last = max(timestamps, key=_order, default=None)
        return PromptCacheClockRecord(clock=row['prompt_cache_clock'], last_assistant_at=last,
                                      generation=self._generation(cut.rows, session_id))

    def original_model_usage(self):
        return tuple(row for _, row in UsageCut(self._ctx).ledger)

    def recent_route(self, session_id):
        self._flush_for_read()
        from .original_compression import _order
        rows = [(order, row) for order, row in UsageCut(self._ctx).ledger
                if row['session_id'] == session_id and row['task'] == ''
                and row['model'] != 'unknown' and row['billing_provider'] != '']
        if not rows:
            return None
        _, row = max(rows, key=lambda pair: (_order(pair[1]['last_seen']), pair[0]))
        return RouteUsage(route=BillingRoute(model=row['model'], billing_provider=row['billing_provider'],
            billing_base_url=row['billing_base_url'], billing_mode=row['billing_mode']), api_call_count=row['api_call_count'])

    def _apply_delta(self, session_id, delta):
        body = {key: getattr(delta.tokens, key) for key in COUNTERS[:-1]}
        body['api_call_count'] = delta.api_call_count
        body['task'] = delta.task or ''
        if delta.source:
            body['source'] = delta.source
        for key in ('estimated_cost_usd', 'actual_cost_usd', 'cost_status', 'cost_source', 'pricing_version', 'prompt_cache_clock'):
            value = getattr(delta, key)
            if value is not None:
                body[key] = value
        if delta.route is not None:
            for key in ('model', 'billing_provider', 'billing_base_url', 'billing_mode'):
                value = getattr(delta.route, key)
                if value is not None:
                    body[key] = value
        write(self._ctx, session_id, body)

    def queue_usage(self, session_id, delta):
        self._ctx.require_writable()
        try:
            with self._order.submission():
                self._apply_delta(session_id, delta)
        except PersistenceError:
            # Preserve the backend-neutral best-effort turn boundary, but never
            # claim a clean drain after losing or refusing an accounting delta.
            # A new CAS is not permission to replay this uncertain delta.
            logging.getLogger(__name__).warning('Physical usage delta not acknowledged for %s', session_id, exc_info=True)

    def flush_usage(self, timeout=5.0):
        return self._order.flush(timeout)

    def record_auxiliary_usage(self, session_id, task, *, model=None, billing_provider=None,
                               billing_base_url=None, tokens=TokenCounts(), estimated_cost_usd=None, api_call_count=1):
        self._ctx.require_writable()
        if not session_id or not task:
            return
        body = {key: getattr(tokens, key) for key in COUNTERS[:-1]}
        body.update(auxiliary=True, task=task, api_call_count=1 if api_call_count is None else int(api_call_count))
        for key, value in (('model', model), ('billing_provider', billing_provider),
                           ('billing_base_url', billing_base_url), ('estimated_cost_usd', estimated_cost_usd)):
            if value is not None:
                body[key] = value
        with self._order.submission():
            write(self._ctx, session_id, body)

    def usage_totals(self, query=UsageTotalsQuery()):
        out = self._ctx.transport.request('GET', '/v1/usage/totals', query={
            **self._ctx.coordination_owner.wire(), 'profile_name': self._ctx.profile,
            'min_messages': query.min_message_count, 'include_archived': 'true' if query.include_archived else 'false',
        }, entity='usage')
        if type(out) is not dict or type(out.get('tokens')) is not int or type(out.get('cost_usd')) not in (float, int):
            raise bad()
        return UsageTotals(tokens=out['tokens'], cost_usd=float(out['cost_usd']))

    def usage_counters(self):
        raise CapabilityUnsupported('aurora:physical-global-counters')

    def set_billing_route(self, session_id, *, provider, base_url, billing_mode=None):
        raise CapabilityUnsupported('aurora:physical-set-billing-route')

    def auxiliary_usage_by_task(self, session_id):
        if not session_id:
            return {}
        cut = UsageCut(self._ctx)
        ids, current = set(), session_id
        for _ in range(100):
            row = cut.sessions.get(current)
            if row is None or current in ids:
                break
            ids.add(current)
            from ...sqlite.conversation._store.sessions import _parse_model_config
            if _parse_model_config(row['model_config']).get('_branched_from'):
                break
            current = row['parent_session_id']
        buckets = {}
        for _, row in cut.ledger:
            if row['session_id'] not in ids or not row['task']:
                continue
            bucket = buckets.setdefault(row['task'], dict.fromkeys(COUNTERS + ('estimated_cost_usd',), 0))
            for key in bucket:
                bucket[key] += row[key]
        return {task: AuxiliaryTaskUsage(task=task, api_call_count=row['api_call_count'],
            tokens=TokenCounts(**{key: row[key] for key in COUNTERS[:-1]}), estimated_cost_usd=row['estimated_cost_usd'])
                for task, row in buckets.items()}
