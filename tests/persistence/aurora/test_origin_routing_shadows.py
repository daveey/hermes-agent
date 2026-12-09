"""Unselected rollback routes can save without mutating retained source shadows."""
import json

import pytest

from tests.persistence.aurora.legacy._routing import AuroraRouting
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_origin_source as helpers

retained = helpers.retained
source = helpers.source
freeze = helpers.freeze


def rows(r):
    return r.local.read(lambda c: [tuple(row) for row in c.execute('SELECT * FROM gateway_routing ORDER BY scope,session_key')], default=None)


def test_full_routing_save_preserves_verified_frozen_shadow(retained):
    r = retained
    sealed = freeze(r)
    routing = AuroraRouting(r.local)
    raw = sealed.rows()['routing'][0]['entry_json']
    before = rows(r)[0]
    assert routing.replace_routing_entries({r.route: raw, 'unrelated': '{}'}) == set()
    assert next(row for row in rows(r) if row[1] == r.route) == before
    assert source.read(r.local, r.owner, r.sid, 7) == sealed
    assert routing.replace_routing_entries({r.route: raw, 'other': '{}'}) == set()
    assert set(routing.load_routing_entries()) == {r.route, 'other'}


@pytest.mark.parametrize('damage', ['omit', 'change', 'alias', 'other_scope', 'missing_guard'])
def test_frozen_routing_noop_is_not_mutation_or_alias_permission(retained, damage):
    r = retained
    sealed = freeze(r)
    raw = sealed.rows()['routing'][0]['entry_json']
    entries = {r.route: raw, 'unrelated': '{}'}
    mutations = {
        'omit': lambda: entries.pop(r.route),
        'change': lambda: entries.update({r.route: json.dumps({**json.loads(raw), 'last_prompt_tokens': 1})}),
        'alias': lambda: entries.update({'alias': json.dumps({**json.loads(raw), 'session_key': 'alias'})}),
        'missing_guard': lambda: r.local.write(lambda c: c.execute('DROP TRIGGER retained_origin_gateway_routing_update_v1')),
        'other_scope': lambda: None,
    }
    mutations[damage]()
    before = rows(r)
    with pytest.raises(PersistenceError):
        AuroraRouting(r.local).replace_routing_entries(entries, routing_scope='other' if damage == 'other_scope' else '')
    assert rows(r) == before


def test_fast_routing_save_accepts_only_verified_exact_frozen_noop(retained):
    r = retained
    sealed = freeze(r)
    raw = sealed.rows()['routing'][0]['entry_json']
    before = rows(r)
    AuroraRouting(r.local).upsert_routing_entry(r.route, raw)
    assert rows(r) == before
    assert source.read(r.local, r.owner, r.sid, 7) == sealed
    with pytest.raises(PersistenceError):
        AuroraRouting(r.local).upsert_routing_entry(r.route, raw + ' ')