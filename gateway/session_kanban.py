"""Ordinary managed turns; local-board Kanban execution is retired.

Aurora's external dispatcher owns card admission. Legacy board paths and frozen
local-board policies cannot authorize execution or local result publication.
"""
import contextlib
import json
from dataclasses import replace

from persistence.core.errors import AuthorityRefusal

KANBAN_TURN_AUTHOR = {'id': 'kanban:dispatcher', 'name': 'Kanban dispatcher', 'is_bot': True}


def build_kanban_policy(connection, params, config):
    raise AuthorityRefusal("local_kanban_retired")


async def run_task(connection, params):
    raise AuthorityRefusal("local_kanban_retired")


def bind_worker_context(frame):
    if json.loads(frame["policy"].get("kanban_json") or "null") is not None:
        raise AuthorityRefusal("local_kanban_retired")


def record_start_failure(frame, exc):
    bind_worker_context(frame)


def record_worker_loss(policy, reason, *, pid=None, bound=False):
    if policy.kanban_json:
        import logging
        logging.getLogger(__name__).warning("Local Kanban worker loss: local board mutation is disabled")


def worker_result(path, params):
    raise AuthorityRefusal("local_kanban_retired")


def worker_exit_code(path, params):
    return worker_result(path, params).get("exit_code", 1)


def kanban_launch_policy(task, cwd, config, private=None):
    """The launch policy a claimed card runs, its model resolved by ``task_model`` (shared with the
    dispatcher's pre-spawn refusal). Refuses ``invalid_params`` (field ``model``) only when nothing
    can name one, before a receipt or a worker exists."""
    from gateway.session_policy import build_policy
    from hermes_cli.kanban_worker_preflight import missing_model_detail, task_model
    params = {'source': 'cli', 'cwd': cwd}
    for name, value in (('model', task.model_override), ('provider', task.provider_override), ('reasoning', task.reasoning_effort)):
        if value:
            params[name] = value
    policy = build_policy(params, config, private_secrets={} if private is None else private)
    if policy.model is None:
        model, unresolved = task_model(task, config)
        if unresolved:
            from hermes_constants import get_hermes_home
            raise AuthorityRefusal('invalid_params', field='model', detail=missing_model_detail(task.assignee, get_hermes_home()))
        policy = replace(policy, model=model)
    return policy


def run_worker_turns(agent, frame, history):
    from gateway.session_managed_worker import worker_turn_scope
    from gateway.session_surface import arm_surface_turn
    with worker_turn_scope(frame):
        # The agent consumes explicit one-turn attributes, not the ContextVar: arm them exactly as
        # the in-process runner does (voice route marker + surface note on the user message).
        arm_surface_turn(agent)
        return _run_worker_turns(agent, frame, history)


@contextlib.contextmanager
def _worker_workspace(frame):
    """A managed worker's chat turn in its session's workspace, as the in-process turn runner binds it
    (#140665): the session id as the terminal task id, the route as the session key (persistent Docker
    keys the workspace container from it) and the frozen cwd as the session's mount. Yields the task
    id, or None for a frame with no session scope (nothing is bound then)."""
    session_id = (frame.get('scope') or {}).get('session_id')
    if not session_id:
        yield None
        return
    from gateway.session_authorities import served_profile_name
    from gateway.session_context import clear_session_vars, set_session_vars
    from gateway.session_policy import bind_turn_workspace, restore_policy
    from session_keys import profile_from_session_key
    policy = restore_policy(frame['policy'])
    route = frame.get('route') or session_id
    # The profile its in-process turns bind, so persistent Docker keys the container they and the
    # session's side agents use (#140665): a served secondary's name, which its routes carry
    # (``agent:<name>:``); none for the launch home, whatever its name (``hermes -p beta gateway``
    # keys ``agent:main:``, and only the default profile runs the multiplexer).
    profile = served_profile_name(frame.get('home'))
    tokens = set_session_vars(session_key=route, session_id=session_id,
                              profile=profile if profile_from_session_key(route) == profile else '')
    try:
        bind_turn_workspace(policy, session_id)
        yield session_id
    finally:
        clear_session_vars(tokens)


def _run_worker_turns(agent, frame, history):
    bind_worker_context(frame)
    from gateway.session_display import worker_display_kwargs
    author = frame.get("turn_author")
    with _worker_workspace(frame) as task_id:
        return agent.run_conversation(
            frame["text"], conversation_history=history, **worker_display_kwargs(),
            **({"task_id": task_id} if task_id else {}),
            **({"turn_author": author} if author is not None else {}))
