"""Kanban helpers; local persistence and dispatch are retired in favor of Aurora."""

from __future__ import annotations

from typing import Any

import argparse

import json

import os

import sys

import time

from pathlib import Path

from hermes_cli import kanban_db as kb

from hermes_cli import kanban_db_connect as kbc

from hermes_cli import kanban_db_dispatch as kbd

from hermes_cli import kanban_db_workspace as kbw

from hermes_cli.kanban_output import _err, _fmt_ts, _print_json

def _kanban_config() -> dict:
    """``config.yaml`` ``kanban:`` section, or ``{}`` when config can't be loaded."""
    try:
        from hermes_cli.config import load_config
        cfg = load_config()
        return (cfg.get("kanban", {}) if isinstance(cfg, dict) else {}) or {}
    except Exception:
        return {}

def _poll_loop(interval: float, tick) -> int:
    """Run ``tick()`` every ``interval`` seconds (floor 0.1) until Ctrl-C."""
    try:
        while True:
            tick()
            time.sleep(max(0.1, interval))
    except KeyboardInterrupt:
        print("\n(stopped)")
        return 0

def _cmd_tail(args: argparse.Namespace) -> int:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _cmd_dispatch(args: argparse.Namespace) -> int:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _cmd_daemon(args: argparse.Namespace) -> int:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _cmd_watch(args: argparse.Namespace) -> int:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _cmd_gc(args: argparse.Namespace) -> int:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _cmd_repair(args: argparse.Namespace) -> int:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')
