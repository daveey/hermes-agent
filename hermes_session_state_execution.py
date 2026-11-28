"""Acquire canonical execution evidence for every validated closure member. [daveey]

Borrow the graph's snapshots. A closure-only parent needs the same executor proof
as a linked card; a replica pull and a lifecycle string are never a heartbeat.
"""
from collections import defaultdict

from hermes_cli.kanban_execution_observations import add_cards


def attach_graph_execution(rows, *, board, path, gateway, profile, live, replica, now):
    from hermes_cli.kanban_primary_execution import attach
    from hermes_cli.kanban_session_acquisition import enrich_session_tasks

    local = {}
    remote = defaultdict(dict)
    for row in rows.values():
        if row.get('board') != board or row.get('partial_source_unknown'):
            continue
        if row.get('gateway'):
            row['remote'] = True
            row['owner_profile'] = row.get('profile') or row.get('owner_profile') or 'default'
            remote[(row['gateway'], row['owner_profile'])][row['id']] = row
        else:
            local[row['id']] = row
    if local and live is not None:
        enrich_session_tasks(live, path, local, observed_at=now, scope=(gateway, profile), replica=replica)
        add_cards(list(local.values()), now=now, gateway=gateway, profile=profile)
    for (owner, owner_profile), selected in remote.items():
        if replica is not None:
            attach(replica, selected, gateway=owner, profile=owner_profile, board=board)
        add_cards(list(selected.values()), now=now, gateway=owner, profile=owner_profile)
