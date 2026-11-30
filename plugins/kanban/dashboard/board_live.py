"""Synchronous legacy live board rows and projection, with passive phase boundaries."""
from contextlib import closing

from hermes_cli.web_read_stages import read_phase
from plugins.kanban.dashboard import board_read, board_rows, board_shadow


def read(api, tenant, include_archived, board, workflow_template_id, current_step_key, done_limit):
    """Retain the API facade's injection seams and all existing refresh behavior."""
    board = api._resolve_board(board)
    done_limit = int(done_limit or 0)

    def build(conn, prev=None, changed=None):
        with read_phase('live_build'), api._la.pass_("kanban.board.rows") as span:
            rows = board_read.materialize(conn, tenant, include_archived, workflow_template_id, current_step_key,
                                          done_limit, diagnostic_inputs=api._diagnostic_inputs, prev=prev, changed=changed)
            span.fallback(not rows["_memo"].get("delta", False))
            span.change(bool(changed))
            span.rows(len(changed) if isinstance(changed, (set, frozenset)) else len(rows["cards"]))
            return rows

    def fallback():
        with closing(api._conn(board=board)) as conn:
            return build(conn)

    with read_phase('live_rows'):
        try:
            path = str(api.kanban_db.kanban_db_path(board=board))
        except Exception:  # health: allow BLE001 -- no path to observe: read uncached, as before
            rows = fallback()
        else:
            rows = board_rows.incremental(
                (path, tenant, bool(include_archived), workflow_template_id, current_step_key, done_limit),
                path, build, fallback)
    with read_phase('live_project'):
        payload = board_read.project(rows, include_archived, api._diagnostics_from_inputs)
    with read_phase('shadow'):
        return board_shadow.for_board(
            payload, lambda: api._conn(board=board),
            (tenant, include_archived, workflow_template_id, current_step_key, done_limit),
            api._diagnostic_inputs, api._diagnostics_from_inputs)
