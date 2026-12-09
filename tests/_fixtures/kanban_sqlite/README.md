# Historical Kanban oracle

This package retains the pre-retirement local board implementation solely for
existing local-storage and older-consumer contract tests. Production never
imports it. It is not a backend choice, migration command, or runtime fallback.

Tests of historical local behavior import these modules explicitly. Tests that
exercise a consumer with call-time `hermes_cli` imports also explicitly import
`local_kanban_oracle`, a scoped pytest fixture that injects this dependency and
restores every binding afterward. It retains the real-home write guard. The
canonical runner executes every test file in a separate process.

Production Aurora tests continue to import `hermes_cli` and the real dashboard.
`tests/hermes_cli/test_kanban_local_retirement.py` proves that disabled flags,
explicit paths, DB pins, nondefault boards, direct mutators, dispatch, and
transactions all refuse the removed engine before opening or changing retained
files. Public board HTTP tests retain their real loopback CP fixture; their
former successful local controls are preserved separately in
`tests/plugins/test_kanban_sqlite_oracle_board.py` while production controls now
require refusal without any engine open.
