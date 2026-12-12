#!/usr/bin/env python3
"""Keep retired SQLite-cell endpoints out of the Aurora client."""
from __future__ import annotations

import argparse
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
RETIRED = re.compile(r"original-cells|listing/v[12](?=/|[\"']|$)")


def check(root: Path) -> list[str]:
    failures = []
    for path in sorted((root / 'persistence' / 'aurora').rglob('*.py')):
        for number, line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), 1):
            if RETIRED.search(line):
                failures.append(f'{path.relative_to(root)}:{number}: retired Aurora cell route')
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    failures = check(parser.parse_args().root)
    for failure in failures:
        print(failure)
    return bool(failures)


if __name__ == '__main__':
    raise SystemExit(main())
