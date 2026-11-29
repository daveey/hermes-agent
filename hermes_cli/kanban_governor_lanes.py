"""Core + qualified lanes read-scope consumer for observational governors.

Prepare outside presentation reservations, then bind to lanes' selected source
inside its existing read_view. This path never invokes dispatch or receipt writers.
"""
from __future__ import annotations

from dataclasses import dataclass

from hermes_cli import kanban_governor_observation as observation


@dataclass(frozen=True)
class Prepared:
    document: dict
    qualified: dict


def prepare(path, *, board, hub=None, now=None):
    doc = observation.sample(path, board=board, hub=hub, now=now)
    return Prepared(doc, observation.consume(path, doc, board=board, hub=hub, now=now))


def revalidate(prepared, *, board, hub=None, now=None):
    return observation.consume(prepared.document['binding']['path'], prepared.document,
                               board=board, hub=hub, now=now)


def in_view(local, evidence, prepared, *, board):
    """A previously qualified cut must still be exactly this lanes source.

    Raw SQL readers and source overlays whose canonical accounting is on another
    DB are deliberately unknown; a local census cannot certify their completeness.
    No network or fresh standalone SQL query is issued here.
    """
    from hermes_cli.kanban_dispatch_owner import connection_db_path, owner_binding
    from hermes_cli.kanban_db_connect import _dispatch_tick_lock
    from hermes_cli import kanban_governor_revision as revision
    from hermes_cli import kanban_governors as gov

    if not isinstance(prepared, Prepared):
        raise ValueError('no qualified observational source')
    prepared = {**prepared.qualified, 'age_s': observation.observation_age(prepared.qualified)}
    binding = prepared['binding']
    path = observation._path(board, connection_db_path(local))
    with _dispatch_tick_lock(path, create_parent=False) as held:
        if not held:
            raise ValueError('observational owner fence unavailable')
        connection_db_path(local)
        gen = revision.read(local)
        if (binding['board'] != board or binding['path'] != str(path) or
                binding['inode'] != list(local._dispatch_identity) or
                any(binding[key] != value for key, value in gen.items()) or
                any(binding[key] != value for key, value in owner_binding(path).items())):
            raise ValueError('observation no longer matches qualified lanes cut')
        # Compare selected open rows too: a long-lived old snapshot cannot be
        # mistaken for a newer observed census with coincidentally equal totals.
        from hermes_cli.kanban_governor_source import qualify
        rows, selected = qualify(local, evidence, board=board, gateway=binding['gateway'],
                                 head=binding['feed_revision'], expected=prepared['task_cut'])
        if selected != binding['selected_source']:
            raise ValueError('canonical lanes source differs from observed board cut')
        if [[r['id'], r['status'], r.get('sync_version'), r['assignee']] for r in rows] != prepared['task_cut']:
            raise ValueError('lanes task cut differs from observation')
        open_rows = [row for row in rows if row['status'] not in ('done', 'archived')]
        if len(open_rows) != prepared['open_count']:
            raise ValueError('lanes open-work census differs from observation')
        rules = prepared['rule_observations']
        from hermes_cli.kanban_governor_rules import observe_rows
        if observe_rows(open_rows) != rules:
            raise ValueError('lanes row rule coverage differs from observation')
    empty = prepared['kind'] == 'no_open_work'
    return dict(board=board, available=True, stale=False, age_s=prepared['age_s'],
                kind=prepared['kind'], source=observation.PRODUCER,
                observation=prepared, idle_total=0 if empty else None,
                task_charges=0 if empty else None, cards={}, globals=[],
                governors=[dict(governor=r['id'], cards=None, unknown=True,
                                observed_tasks=rules.get(r['id'])) for r in gov.registry()])
