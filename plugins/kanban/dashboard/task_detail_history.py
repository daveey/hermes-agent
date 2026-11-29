"""Full drawer history without a SQLite/Python GIL handoff for every event."""
from hermes_cli import kanban_db
from plugins.kanban.dashboard.board_event_history import load_rows


def events(conn, task_id: str) -> list[kanban_db.Event]:
    # Keep timestamp/id order in SQLite (including legacy storage-class order),
    # not arrival-id order or normalized Event.created_at order. No rows are cut.
    columns, packed = load_rows(conn, "task_events", [task_id], order=("created_at", "id"))
    if task_id not in packed:
        # Older SQLite, custom text factories and non-JSON scalars stay literal.
        return kanban_db.list_events(conn, task_id)
    return [kanban_db.Event.from_row(dict(zip(columns, row))) for row in packed[task_id]]
