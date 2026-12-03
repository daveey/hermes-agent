"""Read-only stranded entry using the unified dispatcher's selected Aurora client."""
from __future__ import annotations

import json
import sys

from hermes_cli.stranded.census import AuroraCensusError, report


def command(args, client, as_json: bool) -> int:
    """Never select another backend or open the retired SQLite board on a read failure."""
    lane = getattr(args, 'board', None)
    try:
        result = report(client, limit=args.limit, after=args.after or '',
                        lane=None if lane in (None, '', 'default') else lane)
    except (AuroraCensusError, ValueError) as exc:
        print(f'kanban stranded: canonical Aurora census failed; no SQLite fallback ({exc})', file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(f"{result['total_nonterminal']} nonterminal; {result['known_violation_count']} with known violations; "
              f"{result['unknown_count']} with unknown evidence (not invariant success)")
        for row in result['rows']:
            summary = row['summary']
            print(f"{row['task_id']} {row['status']} owner={summary['owner']} {summary['next_action']}: "
                  f"{summary['instruction']}; blocker={summary['blocker']}; trigger={summary['trigger']}; "
                  f"deadline={summary['deadline']} evidence={row['evidence_state']} "
                  f"violations={','.join(row['violations']) or 'none observed'}")
        if result['has_more']:
            print(f"More rows: --after {result['next_after']}")
    return 0


def unavailable(args) -> int:
    """An unconfigured host cannot certify the Aurora board from its local SQLite rows."""
    print('kanban stranded: configure the canonical Aurora control plane; no SQLite fallback', file=sys.stderr)
    return 2
