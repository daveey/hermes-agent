"""Read-only exact-cut expansion; never retry or publish a partial traversal.

Small owners retain their deployed single-page wire contract. Only its explicit
storage_unavailable refusal negotiates the additive paged contract. A missing
paged API on an older CP retains the original refusal, never an empty result.
"""
from __future__ import annotations

import re

from ...core.errors import AuthorityRefusal, StoreUnavailable
from .._worker_graph_rows import bad

SECTIONS = ('sessions', 'messages', 'receipts', 'routing', 'prompts')


def read_cut(client, route, *, hydrated=False, **args):
    try:
        return client.call(route, **args), False
    except AuthorityRefusal as exc:
        if exc.reason != 'storage_unavailable':
            raise
        original = exc
    paged = 'runtime/sessions/original-cells/records/' + ('hydrated/' if hydrated else '') + 'pages/read'
    try:
        return _pages(client, paged, hydrated, args), True
    except StoreUnavailable as exc:
        # No broad fallback/replay: only a definitive old-server 404 is the
        # absence of expansion support. Network and other failures propagate.
        cause = exc.__cause__
        if getattr(cause, 'status', None) == 404:
            raise original from exc
        raise


def _cursor(value, sections):
    if type(value) is not dict or value.keys() != {'section', 'after'}:
        raise bad()
    section, after = value['section'], value['after']
    if section not in sections:
        raise bad()
    if after is not None:
        if section == 'sessions':
            if type(after) is not str or not after or len(after) > 4096:
                raise bad()
        elif type(after) is not int or not -(2**63) <= after < 2**63:
            raise bad()
    return section, after


def _pages(client, route, hydrated, args):
    sections = SECTIONS if hydrated else SECTIONS[:-1]
    result = {key: [] for key in sections}
    cut_id, cursor, revision = None, None, None
    while True:
        continuation = {} if cursor is None else dict(cut_id=cut_id, cursor=cursor)
        value = client.call(route, **args, **continuation)
        if (value.keys() != {'protocol','cut_id','section','next_cursor','data'}
                or value['protocol'] != 'original-cells-page-v1'
                or type(value['cut_id']) is not str or re.fullmatch('[0-9a-f]{64}', value['cut_id']) is None
                or (cut_id is not None and value['cut_id'] != cut_id)):
            raise bad()
        cut_id = value['cut_id']
        section, after = ('sessions', None) if cursor is None else _cursor(cursor, sections)
        data = value['data']
        keys = set(sections) | ({'prompt_revision'} if hydrated else set())
        if type(data) is not dict or data.keys() != keys or value['section'] != section:
            raise bad()
        for key in sections:
            if type(data[key]) is not list or len(data[key]) > 1000 or (key != section and data[key]):
                raise bad()
        if hydrated:
            current = data['prompt_revision']
            if type(current) is not int or not 0 <= current < 2**63 or (revision is not None and current != revision):
                raise bad()
            revision = current
        following = value['next_cursor']
        index = sections.index(section)
        if following is None:
            if index != len(sections)-1 or data[section]:
                raise bad()
        else:
            next_section, next_after = _cursor(following, sections)
            if data[section]:
                if next_section != section or next_after is None or (after is not None and next_after <= after):
                    raise bad()
            elif index == len(sections)-1 or next_section != sections[index+1] or next_after is not None:
                raise bad()
        result[section].extend(data[section])
        if following is None:
            if hydrated:
                result['prompt_revision'] = revision
            return result
        cursor = following
