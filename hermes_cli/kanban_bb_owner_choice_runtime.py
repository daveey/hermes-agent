"""Private BB owner CLI. IDs only; no Desktop operations or execution authority."""
from __future__ import annotations

import json
import re
import sys

from hermes_cli.kanban_bb_owner_choice.apply import apply
from hermes_cli.kanban_bb_owner_choice.receipt import receipt


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    commands = {'owner': (2, apply), 'receipt': (1, receipt)}
    command = commands.get(argv[0]) if argv else None
    if (command is None or len(argv) != command[0] + 1
            or (argv[0] == 'receipt' and not re.fullmatch(
                r'bb-owner-receipt-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}', argv[1]))):
        print(json.dumps({'ok': False, 'error': 'usage'}))
        return 64
    try:
        result = command[1](*argv[1:])
    except Exception:  # health: allow BLE001 -- every private failure is unknown; never leak credentials or proof
        print(json.dumps({'ok': False, 'retryable': True, 'error': 'unavailable'}))
        return 3
    print(json.dumps({'ok': True, 'result': result}, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
