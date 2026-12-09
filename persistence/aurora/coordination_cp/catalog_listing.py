"""Original catalogue listing, without projected HTTP rows or a SQL evaluator."""
from __future__ import annotations

import hashlib
import json
import re
from types import SimpleNamespace

from ...conversation.sessions import SessionCountQuery, SessionOrder
from ...core.errors import PersistenceError
from persistence.conversation.session_records import _list_entry
from persistence.conversation.previews import _shape_preview
from .._worker_graph_rows import TABLES, bad, revision, rows as validate_rows
from .catalog_counts import CatalogCounts, _cwd, _marker, _like_chars
from .catalog_selectors import CatalogSelectors, _lower
from .original_cells import scalar
from .listing_observation import ListingObservation
from .original_compression import CompressionCut, _COLUMNS, _order
from .profile_graph import EXTRA_TABLES
from .session_hydration import _prompts, _key
from .transaction import CoordinationClient
from .transcript import prepare
from session_rules.turns import (LEGACY_SUMMARY_PREFIX, SUMMARY_PREFIX, SKILL_EXCERPT_JOINT,
    _MERGED_PRIOR_CONTEXT_HEADER, _MERGED_SUMMARY_DELIMITER, _SUMMARY_END_MARKER)
from persistence.conversation.message_rules import SKILL_SCAFFOLD_SQL_LIKE, AUTO_LOAD_SCAFFOLD_SQL_LIKE


def _digest(source):
    try:
        return hashlib.sha256(json.dumps(source, ensure_ascii=False, sort_keys=True,
            separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise bad() from exc


def _cut(ctx, *, runtime=False):
    endpoint = 'runtime-read' if runtime else 'read'
    value = CoordinationClient(ctx.transport, ctx.coordination_owner).call(
        'runtime/sessions/original-cells/catalog/' + endpoint)
    if type(value) is not dict or value.keys() != {'revisions', 'source', 'cut'}:
        raise bad()
    source = value['source']
    keys = {'transcript', 'ledger', 'topics', 'topics_revision'} | ({'admissions'} if runtime else set())
    if (type(source) is not dict or source.keys() != keys
            or type(value['cut']) is not str or _digest(source) != value['cut']):
        raise bad()
    revision(source['topics_revision'])
    for domain, tables in [('ledger', TABLES), ('topics', EXTRA_TABLES)]:
        selected = [t for t in tables if t.domain == domain]
        if type(source[domain]) is not dict or source[domain].keys() != {t.label for t in selected}:
            raise bad()
        for table in selected:
            validate_rows(source[domain][table.label], table, bounded=True)
    original = source['transcript']['original']
    if type(original) is not dict or original.keys() != {'sessions','messages','receipts','routing','prompts','prompt_revision'}:
        raise bad()
    revision(original['prompt_revision'])
    transcript = dict(source['transcript'], original={k: original[k] for k in ('sessions','messages','receipts','routing')})
    _, sessions = prepare(dict(revisions=value['revisions'], source=transcript, cut=_digest(transcript)))
    seen = set()
    for row in original['receipts']:
        if (type(row) is not dict or row.keys() != {'key','value'} or type(row['key']) is not str
                or row['key'] in seen or row['value'] is not None and type(row['value']) is not str):
            raise bad()
        seen.add(row['key'])
    from collections import Counter
    timestamps = []
    for row in original['messages']:
        if (type(row) is not dict or row.keys() != {'session_id','timestamp'}
                or type(row['session_id']) is not str or row['session_id'] not in sessions):
            raise bad()
        scalar(row['timestamp'])
        timestamps.append((row['session_id'], _digest(row['timestamp'])))
    if Counter(timestamps) != Counter((scalar(row['session_id']), _digest(row['timestamp'])) for row in transcript['messages']):
        raise bad()
    return SimpleNamespace(rows=sessions, prompts=_prompts(original['prompts']),
        messages=original['messages'], receipts=original['receipts'],
        full_messages=[{k: scalar(v) for k,v in row.items()} for row in transcript['messages']],
        admissions=source.get('admissions'))


def _text(value):
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='surrogateescape')
    return str(value)


def _preview(messages, sid):
    prefixes = (SUMMARY_PREFIX.split('Do NOT answer', 1)[0], LEGACY_SUMMARY_PREFIX)
    for row in sorted((m for m in messages if m['session_id'] == sid and m['role'] == 'user'
                       and m['content'] is not None and m['display_kind'] != 'hidden'),
                      key=lambda m: (_order(m['timestamp']), m['id'])):
        source = row['content']
        text = _text(source)
        def substr(start, count=None):
            # SUBSTR preserves BLOB bytes, but mixed-type INSTR counts text
            # characters. A Unicode delimiter does not make those offsets equal.
            value = source if isinstance(source, bytes) else text.split('\x00', 1)[0]
            value = value[max(0, start):] if count is None else value[max(0, start):max(0, start)+count]
            return _text(value)
        standalone = text.lstrip(' \t\r\n').split('\x00', 1)[0].startswith(prefixes)
        index = text.find(_MERGED_SUMMARY_DELIMITER)
        before = substr(0, index) if index >= 0 else ''
        after = substr(index+len(_MERGED_SUMMARY_DELIMITER)) if index >= 0 else ''
        merged = index >= 0 and after.lstrip(' \t\r\n').split('\x00', 1)[0].startswith(prefixes)
        if standalone:
            if _SUMMARY_END_MARKER not in text:
                continue
            raw = substr(text.index(_SUMMARY_END_MARKER)+len(_SUMMARY_END_MARKER))
            if not raw.strip(' \t\r\n'):
                continue
        elif merged:
            raw = before.strip(' \t\r\n')
            if raw.lstrip(' \t\r\n').startswith(_MERGED_PRIOR_CONTEXT_HEADER):
                raw = raw.lstrip(' \t\r\n')[len(_MERGED_PRIOR_CONTEXT_HEADER):].lstrip(' \t\r\n')
            if not raw.strip(' \t\r\n'):
                continue
        else:
            raw = text.replace('\n', ' ').replace('\r', ' ').split('\x00', 1)[0]
            scaffold = any(_lower(text).startswith(_lower(p[:-1])) for p in
                           (SKILL_SCAFFOLD_SQL_LIKE, AUTO_LOAD_SCAFFOLD_SQL_LIKE))
            if scaffold:
                raw = raw[:400] + SKILL_EXCERPT_JOINT + raw[-400:] if len(text) > 800 else raw[:800]
            else:
                raw = raw.lstrip(' \t\r\n')[:63]
        return _shape_preview(raw)
    return ''


def _contains(value, needle):
    # Escaped LIKE '%needle%' folds ASCII and stops both operands at NUL.
    # A NUL inside the pattern also removes its trailing '%' wildcard.
    candidate = _like_chars(_lower(value).encode('utf-8', errors='surrogateescape'))
    target = _like_chars(needle.encode('utf-8', errors='surrogateescape'))
    if '\x00' in needle:
        return not target or candidate[-len(target):] == target
    return any(candidate[i:i+len(target)] == target for i in range(len(candidate)+1))


class CatalogListing:
    def __init__(self, ctx, *, runtime=False):
        try:
            self.cut = _cut(ctx, runtime=True) if runtime else ListingObservation(ctx)
            self.bounded = not runtime
        except PersistenceError:
            # AuthorityRefusal is also ValueError, but is not malformed source.
            raise
        except (KeyError, TypeError, ValueError, IndexError, OverflowError, RecursionError) as exc:
            raise bad() from exc
        self.rows = self.cut.rows
        self.counts = CatalogCounts.__new__(CatalogCounts)
        self.counts.rows = self.rows
        if self.bounded:
            self.counts._superseded = self._superseded
        else:
            self.counts.receipts = {r['key']:r['value'] for r in self.cut.receipts}
        self.selectors = CatalogSelectors.__new__(CatalogSelectors)
        self.selectors.cut = self.cut
        self.selectors.rows = self.rows
        self.selectors.activity = dict(self.cut.activity) if self.bounded else {}
        if self.bounded:
            self.compression = self.cut.cut
            return
        from .original_compression import _trusted
        for m in self.cut.messages:
            stamp = scalar(m['timestamp'])
            if _trusted(stamp):
                sid = m['session_id']
                self.selectors.activity[sid] = max(stamp, self.selectors.activity.get(sid, stamp))
        self.compression = CompressionCut([{k:r[k] for k in _COLUMNS} for r in self.rows.values()],
            [dict(session_id=m['session_id'], timestamp=scalar(m['timestamp'])) for m in self.cut.messages])

    def _superseded(self):
        result = set()
        for lineage in self.cut.lineages():
            starts = [sid for i, sid in enumerate(lineage) if i == 0
                      or self.rows.get(lineage[i-1], {}).get('end_reason') == 'session_reset']
            result.update(starts[:-1])
        return result

    def rich(self, sid, compact):
        if sid not in self.rows:
            return None
        if self.bounded:
            original, prompts = self.cut.record(sid)
            if original is None:
                # The target disappeared between independent observations.
                raise bad()
            row = dict(original)
        else:
            row, prompts = dict(self.rows[sid]), self.cut.prompts
        if compact:
            for k in ('system_prompt', 'system_prompt_hash', 'git_metadata_generation'):
                row.pop(k, None)
        else:
            body = prompts.get(_key(row.get('system_prompt_hash')))
            if body is not None:
                row['system_prompt'] = body
        row['last_active'] = self.selectors.last_active(sid)
        row['preview'] = _preview(self.cut.messages(sid) if self.bounded else self.cut.full_messages, sid)
        return row

    def summary(self, sid, compact=False):
        row = self.rich(sid, compact)
        return _list_entry(None, row, compact=compact) if row is not None else None

    def chain(self, sid):
        pending, result = [sid], []
        while pending:
            current = pending.pop(0)
            if current in result:
                raise bad()
            result.append(current)
            if self.rows[current]['end_reason'] == 'compression':
                pending.extend(r['id'] for r in self.rows.values() if r['parent_session_id'] == current
                    and r['source'] != 'tool' and _marker(r, '_branched_from') is None
                    and _marker(r, '_delegate_from') is None and not self.counts._reset(r))
        return result

    def list(self, query, window, compact=False):
        count_query = SessionCountQuery(sources=query.sources, exclude_sources=query.exclude_sources,
            cwd_prefix=query.cwd_prefix, min_message_count=query.min_message_count,
            include_archived=query.include_archived, archived_only=query.archived_only,
            exclude_children=not query.include_children, include_subagents=query.include_subagents,
            local_created_sources=query.local_created_sources)
        def select(q):
            for r in self.counts._selected(q):
                if not query.include_hidden and not query.archived_only and r['hidden'] != 0:
                    continue
                if query.session_key and r['session_key'] != query.session_key:
                    continue
                if query.workspace_key:
                    prefix = query.workspace_key.rstrip('/\\') or query.workspace_key
                    if not (r['git_repo_root'] == prefix or r['git_repo_root'] in (None, '') and _cwd(r['cwd'], prefix)):
                        continue
                yield r
        selected = list(select(count_query))
        if query.order is SessionOrder.LAST_ACTIVE:
            id_needle = (query.id_query or '').strip().lower()
            needle = (query.search_text or '').strip().lower()
            def match(r):
                chain = [self.rows[s] for s in self.chain(r['id'])]
                if id_needle and not any(_contains(c['id'], id_needle) for c in chain):
                    return False
                plain = re.sub(r'[\W_]+', '', needle)
                return not needle or any(_contains(c['id'], needle) or _contains(c['title'] or '', needle)
                    or plain and _contains(_lower(c['title'] or '').translate(str.maketrans('', '', '-_. ')), plain) for c in chain)
            selected = [r for r in selected if match(r)]
            selected.sort(key=lambda r: (_order(max((self.selectors.last_active(s) for s in self.chain(r['id'])),
                key=_order)), _order(r['started_at']), r['id']), reverse=True)
        else:
            selected.sort(key=lambda r:_order(r['started_at']), reverse=True)
        offset = max(0, window.offset)
        selected = selected[offset:] if window.limit is None or window.limit < 0 else selected[offset:offset+window.limit]
        if query.include_pinned:
            from dataclasses import replace
            pins = sorted(select(replace(count_query, include_archived=True, archived_only=False)),
                          key=lambda r:_order(r['started_at']), reverse=True)
            seen = {r['id'] for r in selected}
            selected += [r for r in pins if r['pinned'] == 1 and r['id'] not in seen]
        heads = {}
        if not query.include_children and self.bounded:
            for lineage in self.cut.lineages():
                starts = [s for i, s in enumerate(lineage) if i == 0
                          or self.rows.get(lineage[i-1], {}).get('end_reason') == 'session_reset']
                heads[starts[-1]] = lineage
        elif not query.include_children:
            for key, raw in self.counts.receipts.items():
                if not key.startswith('gateway.local_policy.v1:'):
                    continue
                try:
                    from .json_extract import extract
                    first = extract(raw, 'lineage', strict=True)
                    first = json.loads(first) if isinstance(first, str) else first
                except (TypeError, ValueError):
                    # Invalid JSON never satisfies the source indexed predicate.
                    continue
                if not isinstance(first, list) or len(first) <= 1:
                    continue
                try:
                    receipt = json.loads(raw)
                    lineage = receipt.get('lineage')
                    if not isinstance(receipt.get('session_id'), str) or not all(isinstance(s, str) for s in lineage):
                        continue
                    starts = [s for i,s in enumerate(lineage) if i == 0 or self.rows.get(lineage[i-1], {}).get('end_reason') == 'session_reset']
                    heads[starts[-1]] = lineage
                except (TypeError, ValueError, AttributeError, IndexError) as exc:
                    raise bad() from exc
        result = []
        for r in selected:
            row = self.rich(r['id'], compact)
            if query.project_compression_tips and not query.include_children and r['end_reason'] == 'compression':
                chain = [r['id']]
                while (nxt := self.compression.step(chain[-1])) is not None and nxt not in chain:
                    chain.append(nxt)
                if len(chain) > 1:
                    tip = self.rich(chain[-1], compact)
                    for k in ('id','ended_at','end_reason','message_count','tool_call_count','title','last_active',
                              'preview','model','system_prompt','cwd','git_branch','git_repo_root'):
                        if k in tip:
                            row[k] = tip[k]
                    if row['title'] is None:
                        row['title'] = next((self.rows[s]['title'] for s in reversed(chain[:-1]) if self.rows[s]['title']), r['title'])
                    row.update(_lineage_root_id=r['id'], _lineage_ids=chain, continuation_kind='compression')
            lineage = heads.get(row.get('_lineage_root_id') or row['id'])
            if lineage is not None:
                row['_lineage_ids'] = list(dict.fromkeys([*lineage, *row.get('_lineage_ids', ())]))
            result.append(_list_entry(None, row, compact=compact))
        return tuple(result)
