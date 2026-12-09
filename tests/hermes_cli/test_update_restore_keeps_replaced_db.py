"""Backups exclude legacy auto-restore artifacts."""

from pathlib import Path

from hermes_cli.backup import _should_exclude


def test_backups_skip_the_kept_copy():
    assert _should_exclude(Path("state.db.replaced-20260101-000000-1"))
    assert _should_exclude(Path("profiles/work/state.db.replaced-20260101-000000-1-wal"))
