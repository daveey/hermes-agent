"""In-flight-only joining for overlapping task-drawer history reads. [daveey]"""
from typing import Optional

from fastapi import Query

from hermes_cli.web_thread_lanes import lane_runner


def mount(router, get_task, coalesced_read, current_board):
    # Track four shared flights; excess keys retain the lane's queue deadline.
    # All histories, including overflow, use the bounded kanban lane rather
    # than filling AnyIO's default pool with independent SQLite readers.
    read = coalesced_read(get_task, admission_key=lambda a: tuple(a.values()),
                          max_concurrent=4, overflow_to_runner=True,
                          thread_runner=lane_runner("kanban"))

    @router.get("/tasks/{task_id}")
    async def get_task_endpoint(
        task_id: str, board: Optional[str] = Query(None),
        run_state_type: Optional[str] = Query(None, description="With run_state_name: filter runs by column 'status' or 'outcome'"),
        run_state_name: Optional[str] = Query(None, description="With run_state_type: exact value for that run column")):
        # Select before keying: a board switch must never join the old board.
        return await read(task_id=task_id, board=board or current_board(),
                          run_state_type=run_state_type, run_state_name=run_state_name)
