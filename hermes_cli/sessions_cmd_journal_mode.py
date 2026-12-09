"""`hermes sessions set-journal-mode delete|wal` — the offline self-service path for #100896.

``database.journal_mode: delete`` can never self-apply on a store that is already WAL:
``apply_wal_with_fallback`` deliberately never live-downgrades (#68545 — other gateway/cron/worker connections
may hold uncheckpointed WAL commits). Before this command the only escape hatch was an undocumented hand-run
``PRAGMA journal_mode=DELETE``. This runs it through the store admin's ``set_journal_mode``, under the same
admission the maintenance paths use: refuse while ANY foreign process holds the file or a sidecar, flip without
waiting out openers, then verify the header bytes 18/19 SQLite writes for the mode.
"""
from __future__ import annotations



def cmd_set_journal_mode(args) -> int:
    """Refuse the obsolete local maintenance command before touching retained bytes."""
    print("✗ Local database journal conversion is retired; session persistence requires Aurora.")
    return 1
