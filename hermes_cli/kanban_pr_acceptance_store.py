"""Persist acceptance with the same ownership snapshot as the terminal write."""

from __future__ import annotations

from hermes_cli.kanban_db_connect import write_txn

from hermes_cli.kanban_pr_acceptance import _PR, collect_acceptance

def _snapshot(conn, task_id):
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def prepare_acceptance(conn, task_id, expected_run_id, metadata):
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def record_acceptance(conn, task_id, acceptance):
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')
