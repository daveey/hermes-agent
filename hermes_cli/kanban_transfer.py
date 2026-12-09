"""Kanban helpers; local persistence and dispatch are retired in favor of Aurora."""

from __future__ import annotations

import contextlib

import json

import shutil

import tempfile

import time

from pathlib import Path

from typing import Any, Optional

from hermes_cli import kanban_db as kb

from hermes_cli import kanban_db_connect as kbc

from hermes_cli.archive_safe import (
    archive_root_dirs,
    copy_regular_files,
    make_targz,
    safe_extract_targz,
)

ARCHIVE_FORMAT = "hermes-kanban-board"

ARCHIVE_FORMAT_VERSION = 1

def _placeholders(items) -> str:
    return ", ".join("?" * len(items))

def _snapshot_db(source: Path, target: Path) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _scrub_local_state(conn: Any) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

def _count_rows(conn: Any) -> dict[str, int]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def export_board(board: Optional[str], output_path: str, *, include_attachments: bool=True, include_logs: bool=False) -> dict[str, Any]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _available_slug(preferred: str) -> str:
    """``preferred`` or the first free ``<preferred>-N``. ``default`` always
    exists, so a default-board export lands as ``default-2``."""
    if not kb.board_exists(preferred):
        return preferred
    # Leave headroom for the suffix inside the 64-char slug limit.
    stem = preferred[:58].rstrip("-_") or "board"
    n = 2
    while kb.board_exists(f"{stem}-{n}"):
        n += 1
    return f"{stem}-{n}"

def _read_manifest(root: Path) -> dict[str, Any]:
    path = root / "manifest.json"
    if not path.exists():
        raise ValueError("archive is not a Hermes kanban board export (no manifest.json)")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"archive manifest is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != ARCHIVE_FORMAT:
        raise ValueError(
            "archive is not a Hermes kanban board export "
            f"(format={manifest.get('format') if isinstance(manifest, dict) else None!r})"
        )
    version = manifest.get("format_version")
    if not isinstance(version, int) or version > ARCHIVE_FORMAT_VERSION:
        raise ValueError(
            f"archive format version {version!r} is newer than this Hermes "
            f"understands (max {ARCHIVE_FORMAT_VERSION}) — update Hermes and retry"
        )
    return manifest

def _read_board_metadata(path: Path) -> dict[str, Any]:
    """Read an archive's ``board.json``, tolerating a missing/broken file."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}

def _relocate_imported_rows(conn: Any, slug: str) -> tuple[dict[str, int], list[str]]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def import_board(archive_path: str, slug: Optional[str]=None, *, activate: bool=False) -> dict[str, Any]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')
