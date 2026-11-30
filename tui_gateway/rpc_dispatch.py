"""JSON-RPC admission and worker dispatch. Rebound onto the server namespace."""

from __future__ import annotations

from .method_ctx import bind_module


def handle_request(req: dict) -> dict | None:
    from hermes_cli.backend_retirement import retirement

    with retirement.work() as admitted:
        if not admitted:
            return _err(req.get("id"), 5035, "backend is retiring; reconnect to continue")
        with _activity_scope(req):
            return _handle_admitted_request(req)


def _method_is_work(req) -> bool:
    from tui_gateway.contracts import activity

    return activity.is_work(req.get("method") if isinstance(req, dict) else None)


def _activity_scope(req):
    """Inline work scope, entered BEFORE validation/handler invocation. Passive polling
    (contracts.activity.PASSIVE_METHODS) never reserves; unclassified/unknown => work."""
    from hermes_cli.local_work_threads import _Nothing, work_scope

    if not _method_is_work(req):
        return _Nothing()
    method = req.get("method") if isinstance(req, dict) else None
    return work_scope("rpc", f"rpc:{method}" if isinstance(method, str) and method else "rpc:invalid")


def _handle_admitted_request(req: dict, *, queue_ns: int = 0) -> dict | None:
    normalized = _normalize_request(req)
    if isinstance(normalized, dict):
        return normalized
    rid, method, params = normalized
    if not (fn := _methods.get(method)):
        return _err(rid, -32601, _contracts.unknown_method_message(method))
    # Test doubles register straight into ``_methods`` without a contract; every production
    # handler comes through ``register_method`` and therefore has one.
    contract = _contracts.METHODS.get(method)
    if contract is not None:
        params, problem = _contracts.validate_params(contract, params)
        if problem is not None:
            return _err(rid, 4000, problem)
    from hermes_cli import execution_timing, loop_accounting  # one ``rpc/<method>`` pass per handled request
    from hermes_cli.config_backend import ConfigBackendUnavailable

    token = _current_rpc_method.set(method)
    t0 = time.perf_counter_ns()
    c0 = time.thread_time_ns()
    rpc_failed = False
    try:
        with loop_accounting.pass_(f"rpc/{method}", request=True):
            response = fn(rid, params)
        if isinstance(response, dict) and "error" in response:
            rpc_failed = True
    except ProfileUnavailableError as exc:
        rpc_failed = True
        return _err(rid, 4064, str(exc))
    except SessionNotOwned as exc:  # an off-turn transcript writer lost its idle-released chat: nothing written
        rpc_failed = True
        return _session_not_owned_err(rid, exc)
    except ConfigBackendUnavailable as exc:
        # A SystemExit on purpose (readers must not fall back to defaults), so no ``except
        # Exception`` below catches it: this request still owes its caller one answer.
        rpc_failed = True
        return _err(rid, 4064, str(exc.code))
    except BaseException:
        rpc_failed = True
        raise
    finally:
        execution_timing.record(
            "rpc",
            method,
            wall_ns=time.perf_counter_ns() - t0,
            cpu_ns=time.thread_time_ns() - c0,
            queue_ns=queue_ns,
            error=rpc_failed,
        )
        _current_rpc_method.reset(token)
    if contract is not None and isinstance(response, dict) and isinstance(response.get("result"), dict):
        _contracts.check_params_accepted(contract, params)
        _contracts.check_result(contract, response["result"])
    return response


def dispatch(req: dict, transport: Optional[Transport] = None) -> dict | None:
    """Route inbound RPCs — long handlers to the pool (returns None; the worker writes its own
    response via the bound transport), everything else inline (returns the response dict).
    *transport* pins every write of this request — events included — to that transport;
    omitted → the module stdio transport (``tui_gateway.entry`` behaviour)."""
    t = transport or _stdio_transport
    token = bind_transport(t)
    try:
        from tui_gateway import server_requests
        if server_requests.is_response_frame(req):
            # The renderer answering one of OUR requests (clarify, approval, …): no response frame goes back.
            if not server_requests.resolve_response(req, t) and not _relay_compute_host_response(req):
                logger.debug("dropping response for unknown server request id=%r", req.get("id"))
            return None
        normalized = _normalize_request(req)
        if isinstance(normalized, dict):
            return normalized
        if normalized[1] not in _LONG_HANDLERS:
            return handle_request(req)
        from hermes_cli.backend_retirement import retirement

        # Reserve BEFORE enqueueing: a queued handler has accepted work even though no worker runs yet.
        if not retirement.acquire():
            return _err(req.get("id"), 5035, "backend is retiring; reconnect to continue")
        from hermes_cli.local_work import ACTIVE_SCOPE
        from hermes_cli.local_work_threads import begin_work, end_work

        # Activity reservation precedes submit too (queued handler = accepted work); the physical
        # worker releases in its own finally, a cancelled-before-start future via the done callback.
        work = begin_work("rpc", f"rpc:{normalized[1]}") if _method_is_work(req) else None
        try:
            ctx = contextvars.copy_context()  # the pool worker must see the bound transport
            owner = normalized[2].get("owner")
            if normalized[1] in _CONNECTOR_RPC_METHODS and isinstance(owner, dict) and owner.get("type") == "session":
                ctx.run(_capture_connector_rpc_owner, normalized[2])

            enqueued_ns = time.perf_counter_ns()

            def run():
                scope_token = ACTIVE_SCOPE.set(work.owner) if work is not None else None
                queue_ns = max(0, time.perf_counter_ns() - enqueued_ns)
                try:
                    try:
                        resp = _handle_admitted_request(req, queue_ns=queue_ns)
                    except Exception as exc:
                        logger.exception("pool RPC handler failed for method=%r id=%r", normalized[1], req.get("id"))
                        resp = _err(req.get("id"), -32000, f"handler error: {exc}")
                    if resp is not None:
                        t.write(resp)
                finally:
                    if scope_token is not None:
                        ACTIVE_SCOPE.reset(scope_token)
                    end_work(work)
            # [daveey] Through the per-method cap: a method already on its share of the workers waits in
            # its own FIFO, so one slow, re-requested method cannot hold every worker. The done hook also
            # releases cancelled queued futures and calls that could never start; the worker's own finally
            # would never execute for those.
            _method_lanes.run(_pool.submit, normalized[1], lambda: ctx.run(run),
                              lambda: (end_work(work), retirement.release()))
        except BaseException:
            end_work(work)
            retirement.release()
            raise
        return None
    finally:
        reset_transport(token)


def register(server):
    bind_module(globals(), server)
