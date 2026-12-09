"""Public runtime catalogue reads over one complete original admission cut.

Admission membership is not a delegation ledger or a transcript message floor.
No epoch allocation, projected per-ID read, SQL evaluator or retry participates.
"""
from __future__ import annotations

import re

from ...authority.bindings import cron_run_from_request, legacy_cron_run_job
from ...authority.vocabulary import CRON_PRINCIPAL_ID
from ...conversation.sessions import (CronRunEntry, CronRunIdentity, LiveListingFacts,
    LiveListingRow, PendingAdmissionRef)
from persistence.conversation.session_records import _list_entry, _recency_entry
from .._worker_graph_rows import bad
from .catalog_counts import _cwd
from .catalog_listing import CatalogListing
from .json_extract import extract
from .original_compression import _order
from .subagent_rows import text_affinity

_POLICY = 'gateway.local_policy.v1:'
_KEYS = {'admission_id','seq','principal_id','request_id','target_session_id','status'}


def _admissions(value):
    if type(value) is not list or len(value) > 10000:
        raise bad()
    previous, seen = None, set()
    for row in value:
        if (type(row) is not dict or row.keys() != _KEYS
                or type(row['seq']) is not int or not -(2**63) <= row['seq'] < 2**63
                or previous is not None and row['seq'] <= previous
                or type(row['admission_id']) is not str or row['admission_id'] in seen
                or type(row['target_session_id']) is not str
                or row['status'] not in ('queued','started','unknown','terminal')):
            raise bad()
        for key in ('principal_id','request_id'):
            if row[key] is not None and type(row[key]) is not str:
                raise bad()
        previous = row['seq']
        seen.add(row['admission_id'])
    return value


def _extract(raw, *fields):
    try:
        for index, field in enumerate(fields):
            raw = extract(raw, field, strict=True, object_only=index < len(fields)-1)
        return raw
    except (TypeError, ValueError):
        return None


def _page(rows, window):
    rows = rows[max(0,window.offset):]
    return rows if window.limit is None or window.limit < 0 else rows[:window.limit]


def _source(row, sources, surfaces):
    if not sources:
        return True
    if not surfaces:
        return row['source'] in sources
    return (row['source'] in [s for s in sources if s != 'local']
            or row['source'] == 'local' and row['created_source'] in surfaces)


class RuntimeCatalog:
    def __init__(self, ctx):
        self.catalog = CatalogListing(ctx, runtime=True)
        self.rows = self.catalog.rows
        self.admissions = _admissions(self.catalog.cut.admissions)
        self.receipts = self.catalog.counts.receipts

    def search(self, sources, workspace, surfaces, skip_stubs, window):
        admitted = {a['target_session_id'] for a in self.admissions}
        def selected(row):
            if not _source(row, sources, surfaces):
                return False
            if skip_stubs and row['id'] not in admitted:
                count = row['message_count']
                if count is None or _order(count) <= _order(0):
                    return False
            if workspace:
                prefix = workspace.rstrip('/\\') or workspace
                return (row['git_repo_root'] == prefix
                        or row['git_repo_root'] in (None,'') and _cwd(row['cwd'],prefix))
            return True
        rows = [r for r in self.rows.values() if selected(r)]
        rows.sort(key=lambda r:(_order(self.catalog.selectors.last_active(r['id'])),
                                _order(r['started_at']),r['id']), reverse=True)
        return tuple(_recency_entry(self.catalog.rich(r['id'],False)) for r in _page(rows,window))

    def identity(self, sid):
        legacy = legacy_cron_run_job(sid)
        if legacy is not None:
            return CronRunIdentity(cron_job_id=legacy,cron_execution_id=None)
        first = next((a for a in self.admissions if a['target_session_id']==sid
                      and a['principal_id']==CRON_PRINCIPAL_ID),None)
        if first is None:
            return None
        found = cron_run_from_request(first['request_id'])
        policy = self.policy_job(sid)
        if found is None and isinstance(policy,str):
            found = cron_run_from_request(first['request_id'],policy)
        return CronRunIdentity(cron_job_id=found[0],cron_execution_id=found[1]) if found else None

    def policy_job(self, sid):
        request = _extract(self.receipts.get(_POLICY+sid),'policy','request_json')
        return _extract(request,'cron_job','id')

    def cron_admissions(self, job):
        lo = 'cron:'+job+':'
        hi = lo[:-1]+';'
        length = len(lo.split('\x00',1)[0])
        found = {}
        # The original correlated LIMIT 1 uses the covering UNIQUE index on
        # principal,target,request. It is request order, NOT admission seq.
        for adm in sorted(self.admissions,key=lambda a: _order(a['request_id'])):
            request = adm['request_id']
            if adm['principal_id'] != CRON_PRINCIPAL_ID or request is None or not lo <= request < hi:
                continue
            text = request.split('\x00',1)[0]
            unambiguous = text[5:].find(':')+1 == length-5 and ':' not in text[length:]
            if unambiguous or self.policy_job(adm['target_session_id']) == job:
                found.setdefault(adm['target_session_id'],text[length:])
        return found

    def cron(self, job, window):
        admitted = self.cron_admissions(job)
        prefix = 'cron_'+job+'_'
        hi = prefix[:-1]+'`'
        length = len(prefix.split('\x00',1)[0])
        def legacy(sid):
            return prefix <= sid < hi and re.fullmatch('[0-9]{8}_[0-9]{6}',sid.split('\x00',1)[0][length:]) is not None
        rows = [r for r in self.rows.values() if r['source']=='cron' and (r['id'] in admitted or legacy(r['id']))]
        rows.sort(key=lambda r:(_order(r['started_at']),r['id']),reverse=True)
        return tuple(CronRunEntry(entry=_list_entry(None,self.catalog.rich(r['id'],False)),
            cron_job_id=job,cron_execution_id=admitted.get(r['id'])) for r in _page(rows,window))

    def live(self, ids):
        selected = set(ids)
        rows, pending = {}, {}
        for sid,row in self.rows.items():
            if sid not in selected:
                continue
            target = text_affinity(_extract(self.receipts.get(_POLICY+sid),'entry','session_id'))
            routed = self.rows.get(target) if isinstance(target,str) else None
            rows[sid] = LiveListingRow(id=sid,source=row['source'] or '',title=row['title'],
                started_at=float(row['started_at'] or 0.),ended_at=row['ended_at'],
                message_count=row['message_count'],model=row['model'],hidden=bool(row['hidden']),
                archived=bool(row['archived']),runtime_revision=int(row['runtime_revision'] or 0),
                runtime_generation=int(row['runtime_generation'] or 0),
                target_ended_at=routed['ended_at'] if routed else None,
                last_activity_at=row['last_activity_at'],last_activity_description=row['last_activity_description'])
        for adm in self.admissions:
            sid = adm['target_session_id']
            if sid in selected and adm['status'] in ('queued','started','unknown'):
                pending.setdefault(sid,[]).append(PendingAdmissionRef(
                    admission_id=adm['admission_id'],seq=adm['seq'],status=adm['status']))
        return LiveListingFacts(rows=rows,pending={sid:tuple(refs) for sid,refs in pending.items()})
