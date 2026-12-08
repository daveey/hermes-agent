"""Version-one controlled listing wire; SQLite remains the semantic oracle."""
import json

from persistence.aurora.coordination_cp.listing_observation import METADATA, PREVIEW
from persistence.aurora.coordination_cp.original_cells import scalar
from persistence.aurora.coordination_cp.original_compression import _trusted
from tests.persistence.aurora.test_binding_original_cells import tagged

PATH = '/v1/coordination/runtime/sessions/listing/v1/'
METADATA_PATH = '/v1/coordination/runtime/sessions/listing/v2/metadata/page'


def respond(path, body, original, messages=()):
    route = 'metadata/page' if path == METADATA_PATH else path.removeprefix(PATH)
    sessions = original['sessions']
    if route == 'metadata/page':
        rows = []
        for index, raw in enumerate(sessions, 1):
            row = {k: scalar(v) for k, v in raw.items()}
            sid = row['id']
            if body['after'] is not None and sid <= body['after']:
                continue
            stamps = [scalar(m['timestamp']) for m in original['messages'] if m['session_id'] == sid]
            valid = [s for s in stamps if _trusted(s)]
            row.setdefault('source_row_order', index)
            rows.append(dict(representation='original', provenance='source_original', exact_originals_available=True,
                session={k: tagged(row.get(k)) for k in METADATA},
                activity=dict(message_count=len(stamps), has_messages=bool(stamps),
                              trusted_message_at=tagged(max(valid) if valid else None))))
        rows.sort(key=lambda r: scalar(r['session']['id']))
        limit = body['limit']
        return dict(version=2, sessions=rows[:limit],
                    next_cursor=scalar(rows[limit-1]['session']['id']) if len(rows) > limit else None)
    if route == 'record/read':
        row = next((r for r in sessions if scalar(r['id']) == body['session_id']), None)
        references = [] if row is None else [scalar(row[k]) for k in ('system_prompt_hash', 'tool_names')]
        prompts = [r for r in original.get('prompts', []) if scalar(r['hash']) in references]
        return dict(version=1, representation='original', session=row, prompts=prompts)
    if route == 'messages/page':
        rows = [dict(cursor=i, representation='original', message={k: m[k] for k in PREVIEW})
                for i, m in enumerate(messages, 1)
                if scalar(m['session_id']) == body['session_id'] and i > body['after']]
        limit = body['limit']
        return dict(version=1, messages=rows[:limit], next_cursor=rows[limit-1]['cursor'] if len(rows) > limit else None)
    if route == 'receipts/page':
        rows = []
        for i, r in enumerate(original['receipts'], 1):
            if not r['key'].startswith('gateway.local_policy.v1:') or body['after'] is not None and i <= body['after']:
                continue
            try:
                first = json.loads(r['value'].split('\x00', 1)[0], object_pairs_hook=lambda pairs: dict(reversed(pairs)))
            except (ValueError, TypeError, AttributeError):
                first = {}
            try:
                last = json.loads(r['value'])
                valid = True
            except (ValueError, TypeError):
                last, valid = None, False
            first = first if isinstance(first, dict) else {}
            obj = last if isinstance(last, dict) else {}
            entry, policy = first.get('entry'), first.get('policy')
            rows.append(dict(source_row_order=i, key=r['key'], first_lineage=first.get('lineage'),
                first_entry_session_id=tagged(entry.get('session_id') if isinstance(entry, dict) else None),
                first_policy_cron_job_id=tagged(policy.get('cron_job_id') if isinstance(policy, dict) else None),
                body_valid=valid, body_is_object=isinstance(last, dict), session_id=obj.get('session_id'), lineage=obj.get('lineage')))
        limit = body['limit']
        return dict(version=1, receipts=rows[:limit], next_cursor=rows[limit-1]['source_row_order'] if len(rows) > limit else None)
    raise AssertionError(path)
