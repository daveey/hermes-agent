"""Private BB owner CLI. IDs only; no Desktop operations or execution authority."""
from __future__ import annotations

import json
import sys

from hermes_cli.kanban_bb_owner_choice.apply import apply


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 3 or argv[0] != 'owner':
        print(json.dumps({'ok': False, 'error': 'usage'}))
        return 64
    try:
        result = apply(argv[1], argv[2])
    except Exception:  # health: allow BLE001 -- every private failure is unknown; never leak credentials or proof
        print(json.dumps({'ok': False, 'retryable': True, 'error': 'unavailable'}))
        return 3
    print(json.dumps({'ok': True, 'result': result}, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
