"""Public interactive launch policy and invocation control contracts."""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import json
import os
import subprocess
import sys
import threading

import pytest

from agent.deadline import run_bounded_sync
from agent.runtime_scope import bind_state
from gateway.session_context import scoped_current_session_id
from hermes_cli.plugin_runtime import interactive_launch_argv, interactive_launch_env, poll_tool_control
from hermes_cli.plugin_validate_private_imports import is_public_import, private_import_findings
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from hermes_scope import Principal, Scope
from tools import context
from tools.control import copy_context_for_sync_work
from tools.registry import ToolRegistry


PRIVATE = {
    "HERMES_KANBAN_TASK": "task", "HERMES_KANBAN_CLAIM_LOCK": "lock",
    "HERMES_KANBAN_DB": "/board", "HERMES_CONTROL_PLANE_CARD_ID": "card",
    "HERMES_CONTROL_PLANE_RUN_ID": "run", "HERMES_CONTROL_PLANE_LEASE_TOKEN": "lease",
    "HERMES_CONTROL_PLANE_TOKEN": "cp", "HERMES_CONTROL_PLANE_URL": "http://127.0.0.1",
    "HERMES_CP_API_TOKEN": "cp-alias", "HERMES_AURORA_CP_TOKEN": "aurora",
    "HERMES_AURORA_CP_URL": "http://127.0.0.1", "HERMES_WORKER_ID": "worker",
    "HERMES_CHILD_SETTLEMENT_TOKEN": "child", "HERMES_OBSERVER_TOKEN": "observer",
    "HERMES_WATCHDOG_TOKEN": "watchdog", "HERMES_RPC_TOKEN": "rpc",
    "HERMES_RPC_URL": "http://127.0.0.1", "HERMES_DELEGATED_CHILD_CONTEXT": "/board-root",
    "HERMES_CRON_SESSION": "1", "HERMES_RUN_RESULT_FILE": "/result",
    "HERMES_UI_SESSION_ID": "ui", "HERMES_SESSION_ID": "session",
    "HERMES_SESSION_KEY": "key", "HERMES_SESSION_SCOPE_ID": "scope",
    "HERMES_SESSION_SOURCE": "kanban", "HERMES_SESSION_SOURCE_EXPLICIT": "1",
}
KEEP = {
    "PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "HERMES_HOME": "/profile",
    "HERMES_PROFILE": "ordinary", "VIRTUAL_ENV": "/venv", "LANG": "C.UTF-8",
    "HERMES_EXEC_ASK": "1", "HERMES_DISABLE_LAZY_INSTALLS": "1",
    "HERMES_TURN_LEASE_TIMEOUT": "60", "HERMES_AURORA_MODEL_ROUTING": "1",
}


def _registry(handler, name="terminal", *, is_async=False):
    reg = ToolRegistry()
    reg.register(name=name, toolset="test", schema={"name": name, "description": "test",
                 "parameters": {"type": "object", "properties": {}}}, handler=handler, is_async=is_async)
    return reg


@pytest.fixture(autouse=True)
def _own_signals():
    tid = threading.get_ident()
    context.set_interrupt(False, tid)
    try:
        yield
    finally:
        context.set_interrupt(False, tid)


def test_environment_is_pure_and_does_not_mint_descendant_authority():
    source = PRIVATE | KEEP
    before = dict(source)
    assert interactive_launch_env(source) == KEEP
    assert source == before
    assert interactive_launch_env({"HERMES_SESSION_SOURCE": "cli", "HERMES_SESSION_SOURCE_EXPLICIT": "1"}) == {
        "HERMES_SESSION_SOURCE": "cli", "HERMES_SESSION_SOURCE_EXPLICIT": "1"}
    assert interactive_launch_env({}) == {}


@pytest.mark.platforms("posix")
def test_argv_scrubs_preexisting_destination_environment_without_sender_keys():
    # Construct argv without inspecting the sender env; stale capabilities exist ONLY
    # on the simulated persistent destination server. Execute a benign stdlib probe.
    payload = "import os,sys,json; print(json.dumps([dict(os.environ),sys.argv[1:]]))"
    args = [sys.executable, "-I", "-c", payload, "space arg", "$(not a command)", "", "a'b"]
    wrapped = interactive_launch_argv(args)
    assert args[0] == sys.executable
    result = subprocess.run(wrapped, env=PRIVATE | KEEP, capture_output=True, text=True, timeout=15, check=True)
    env, actual_args = json.loads(result.stdout)
    # Native process startup can add platform metadata (CoreFoundation adds
    # __CF_USER_TEXT_ENCODING on macOS). Compare the same clean destination
    # exec, not a Python mapping that predates native process initialization.
    baseline = subprocess.run(args, env=KEEP, capture_output=True, text=True, timeout=15, check=True)
    expected_env, _ = json.loads(baseline.stdout)
    assert {key: expected_env[key] for key in KEEP} == KEEP
    assert env == expected_env
    assert actual_args == args[4:]
    ordinary = KEEP | {"HERMES_SESSION_SOURCE": "cli", "HERMES_SESSION_SOURCE_EXPLICIT": "1"}
    result = subprocess.run(wrapped, env=ordinary, capture_output=True, text=True, timeout=15, check=True)
    env, actual_args = json.loads(result.stdout)
    baseline = subprocess.run(args, env=ordinary, capture_output=True, text=True, timeout=15, check=True)
    expected_env, _ = json.loads(baseline.stdout)
    assert {key: expected_env[key] for key in ordinary} == ordinary
    assert env == expected_env
    assert actual_args == args[4:]


@pytest.mark.parametrize("args", [[], "echo", b"echo", [""], ["echo", "a\0b"], [1]])
def test_bad_argv_refused(args):
    with pytest.raises(ValueError):
        interactive_launch_argv(args)


def test_real_public_checker_keeps_private_backend_and_wildcard_imports_closed(tmp_path):
    names = ("interactive_launch_env", "interactive_launch_argv", "poll_tool_control")
    for name in names:
        assert is_public_import("hermes_cli.plugin_runtime", name)
    assert not is_public_import("hermes_cli.plugin_runtime", "")
    assert not is_public_import("hermes_cli.plugin_runtime", "*")
    assert not is_public_import("tools.context", "acting_for_tid")
    assert not is_public_import("tools.interrupt", "is_interrupted")
    assert not is_public_import("agent.delegation_context", "KANBAN_ENV_KEYS")
    (tmp_path / "__init__.py").write_text("from hermes_cli.plugin_runtime import " + ", ".join(names) + "\n")
    assert private_import_findings(tmp_path) == []
    (tmp_path / "__init__.py").write_text("from tools.context import consume_yield\n")
    assert any("tools.context.consume_yield" in finding for finding in private_import_findings(tmp_path))


def test_raw_dispatch_stop_precedence_persistence_and_coalesced_alias_yield():
    tid = threading.get_ident()
    # A real other thread, not an arbitrary host PID/thread number.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        alias = pool.submit(threading.get_ident).result(timeout=10)
        token = context.acting_for_tid.set(alias)
        try:
            def handle(args):
                context.request_yield(tid)
                context.request_yield(tid)
                context.request_yield(alias)
                context.set_interrupt(True, alias)
                assert poll_tool_control() == "stop"
                assert poll_tool_control() == "stop"
                # Clear stop on alias (which also clears that alias's yield),
                # leaving the current-thread request intact.
                context.set_interrupt(False, alias)
                assert poll_tool_control() == "yield"
                context.request_yield(tid)
                context.request_yield(alias)
                assert poll_tool_control() == "yield"
                assert not context.consume_yield(alias)
                return json.dumps(poll_tool_control())
            assert json.loads(_registry(handle).dispatch("terminal", {})) == "continue"
        finally:
            context.acting_for_tid.reset(token)
            context.set_interrupt(False, alias)
    context.request_yield(tid)
    with pytest.raises(RuntimeError, match="bound synchronous"):
        poll_tool_control()
    assert context.consume_yield(tid)


def test_parallel_threads_do_not_consume_foreign_stop_or_yield():
    barrier = threading.Barrier(2)
    def worker(signal):
        tid = threading.get_ident()
        def handle(args):
            if signal == "stop":
                context.set_interrupt(True, tid)
            else:
                context.request_yield(tid)
            barrier.wait(timeout=10)
            first = poll_tool_control()
            barrier.wait(timeout=10)
            return json.dumps([first, poll_tool_control()])
        try:
            return json.loads(_registry(handle).dispatch("terminal", {}))
        finally:
            context.set_interrupt(False, tid)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        stop = pool.submit(worker, "stop")
        yielding = pool.submit(worker, "yield")
        assert stop.result(timeout=15) == ["stop", "stop"]
        assert yielding.result(timeout=15) == ["yield", "continue"]


def test_async_registry_handler_refuses_without_consuming_thread_signal():
    async def handle(args):
        with pytest.raises(RuntimeError, match="bound synchronous"):
            poll_tool_control()
        return json.dumps("refused")
    tid = threading.get_ident()
    context.request_yield(tid)
    assert json.loads(_registry(handle, is_async=True).dispatch("terminal", {})) == "refused"
    assert context.consume_yield(tid)


def test_same_thread_async_tasks_refuse_without_consuming_each_others_signals():
    async def main():
        ready = asyncio.Event()
        async def task():
            await ready.wait()
            def handle(args):
                with pytest.raises(RuntimeError, match="bound synchronous"):
                    poll_tool_control()
                # A task-bound invocation cannot become valid by copying to a
                # deadline thread, where asyncio.current_task() is None.
                with pytest.raises(RuntimeError, match="bound synchronous"):
                    run_bounded_sync(poll_tool_control, 5)
                # A directly copied task context on a pool thread is still
                # task-originated, without the deadline scrub seam.
                copied = contextvars.copy_context()
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    with pytest.raises(RuntimeError, match="bound synchronous"):
                        pool.submit(copied.run, poll_tool_control).result(timeout=10)
                return json.dumps("refused")
            return json.loads(_registry(handle).dispatch("terminal", {}))
        one, two = asyncio.create_task(task()), asyncio.create_task(task())
        context.request_yield(threading.get_ident())
        ready.set()
        assert await asyncio.gather(one, two) == ["refused", "refused"]
        assert context.consume_yield(threading.get_ident())
    asyncio.run(main())


def test_deadline_context_lifetime_and_recycled_physical_thread():
    saved = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        physical_tid = pool.submit(threading.get_ident).result(timeout=10)
        def handle(args):
            saved.append(contextvars.copy_context())
            context.request_yield(threading.get_ident())
            assert run_bounded_sync(poll_tool_control, 5).value == "yield"
            # An unrelated stale bit on a recycled deadline/pool worker is not an
            # alias of this invocation and must not be consumed.
            context.request_yield(physical_tid)
            copied = contextvars.copy_context()
            with pytest.raises(RuntimeError, match="bound synchronous"):
                pool.submit(copied.run, poll_tool_control).result(timeout=10)
            nested = _registry(lambda args: json.dumps(poll_tool_control()))
            copied = contextvars.copy_context()
            refused = json.loads(pool.submit(copied.run, nested.dispatch, "terminal", {}).result(timeout=10))
            assert "bound synchronous" in refused["error"]
            assert context.consume_yield(physical_tid)
            return json.dumps("ok")
        assert json.loads(_registry(handle).dispatch("terminal", {})) == "ok"
        with pytest.raises(RuntimeError, match="has ended"):
            saved[0].run(poll_tool_control)
        fresh = _registry(lambda args: json.dumps(poll_tool_control()))
        assert json.loads(pool.submit(saved[0].run, fresh.dispatch, "terminal", {}).result(timeout=10)) == "continue"
        # A later dispatch on the same pool thread starts a fresh lifetime.
        assert json.loads(pool.submit(_registry(lambda args: json.dumps(poll_tool_control())).dispatch,
                                      "terminal", {}).result(timeout=10)) == "continue"


def test_sync_invocation_cannot_be_borrowed_by_async_task():
    tid = threading.get_ident()
    def handle(args):
        async def borrowed():
            with pytest.raises(RuntimeError, match="bound synchronous"):
                poll_tool_control()
            with pytest.raises(RuntimeError, match="bound synchronous"):
                run_bounded_sync(poll_tool_control, 5)
            with pytest.raises(RuntimeError, match="bound synchronous"):
                await asyncio.to_thread(poll_tool_control)
            copied = contextvars.copy_context()
            loop = asyncio.get_running_loop()
            with pytest.raises(RuntimeError, match="bound synchronous"):
                await loop.run_in_executor(None, copied.run, poll_tool_control)
            with pytest.raises(RuntimeError, match="bound synchronous"):
                await asyncio.to_thread(run_bounded_sync, poll_tool_control, 5)
        context.request_yield(tid)
        asyncio.run(borrowed())
        return json.dumps(poll_tool_control())
    assert json.loads(_registry(handle).dispatch("terminal", {})) == "yield"


def test_absent_acting_alias_cannot_consume_malformed_foreign_signal():
    # Corruption injection: public producers accept int targets, but an invalid
    # unowned None bit must not become authority via an absent acting alias.
    with context._lock:
        context._yield_threads.add(None)
    try:
        reg = _registry(lambda args: json.dumps(poll_tool_control()))
        assert json.loads(reg.dispatch("terminal", {})) == "continue"
        with context._lock:
            assert None in context._yield_threads
    finally:
        with context._lock:
            context._yield_threads.discard(None)


def test_copied_invocation_pollers_consume_one_atomic_coalesced_request():
    def handle(args):
        context.request_yield(threading.get_ident())
        barrier = threading.Barrier(2)
        results = []
        def poll():
            barrier.wait(timeout=10)
            results.append(poll_tool_control())
        # Exercise the runtime's explicit destination-thread handoff, not an
        # arbitrary Context copy. Real deadline execution is covered above.
        threads = []
        for _ in range(2):
            def run(index=len(threads)):
                threads[index][1].run(poll)
            worker = threading.Thread(target=run)
            copied = copy_context_for_sync_work(worker)
            threads.append((worker, copied))
        for worker, _ in threads:
            worker.start()
        for worker, _ in threads:
            worker.join(timeout=15)
            assert not worker.is_alive()
        assert sorted(results) == ["continue", "yield"]
        return json.dumps(poll_tool_control())
    assert json.loads(_registry(handle).dispatch("terminal", {})) == "continue"


def test_profile_scope_and_session_changes_cannot_borrow_invocation(tmp_path):
    tid = threading.get_ident()
    def handle(args):
        context.request_yield(tid)
        token = set_hermes_home_override(tmp_path / "foreign")
        try:
            with pytest.raises(RuntimeError, match="another profile"):
                poll_tool_control()
        finally:
            reset_hermes_home_override(token)
        with bind_state(Scope(tenant="foreign", agent="foreign", actor=Principal("foreign"),
                              owner=Principal("foreign"), can_administer=False)):
            with pytest.raises(RuntimeError, match="another profile"):
                poll_tool_control()
        with scoped_current_session_id("foreign"):
            with pytest.raises(RuntimeError, match="another profile"):
                poll_tool_control()
        return json.dumps(poll_tool_control())
    assert json.loads(_registry(handle).dispatch("terminal", {})) == "yield"


def test_hosted_registry_dispatch_keeps_allowlist_and_invocation_scope():
    called = []
    def handle(args):
        called.append(True)
        context.request_yield(threading.get_ident())
        return json.dumps(poll_tool_control())
    reg = _registry(handle)
    with bind_state(Scope(tenant="tenant", agent="agent", actor=Principal("user"),
                          owner=Principal("user"), can_administer=False)):
        assert json.loads(reg.dispatch("terminal", {})) == "yield"
        blocked = json.loads(_registry(handle, "plugin_host_tool").dispatch("plugin_host_tool", {}))
        assert "not available to a hosted agent" in blocked["error"]
    assert called == [True]
