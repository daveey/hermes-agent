"""Frozen request-ID entrypoint; canonical implementation never opens SQLite."""
from hermes_cli.aurora_bb_binding.runtime import main

if __name__ == '__main__':
    raise SystemExit(main())
