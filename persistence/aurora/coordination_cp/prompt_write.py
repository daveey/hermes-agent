"""Original prompt/tool-pin UPDATE plus shared prompt GC in one scoped CAS."""

from __future__ import annotations

import copy
import hashlib
import json

from ...core.errors import AuthorityRefusal, PermanentStoreError
from .._runtime_physical import observation
from .._worker_graph_rows import bad, clocks
from .original_cells import scalar
from .session_hydration import _key, _prompts
from .session_records import _rows
from .transaction import CoordinationClient, proven_conflict
from .transcript_edit import cell, digest

PATH = "runtime/sessions/prompts/"


def prepare(reply):
    if type(reply) is not dict or reply.keys() != {"revisions", "source", "cut"}:
        raise bad()
    source = reply["source"]
    if (
        type(source) is not dict
        or source.keys()
        != {"sessions", "messages", "receipts", "routing", "prompts", "prompt_revision"}
        or digest(source) != reply["cut"]
        or type(source["prompt_revision"]) is not int
        or not 0 <= source["prompt_revision"] < 2**63
    ):
        raise bad()
    _rows({k: source[k] for k in ("sessions", "messages", "receipts", "routing")})
    _prompts(source["prompts"])
    return clocks(reply["revisions"]), copy.deepcopy(source)


def reduce(source, sid, operation, payload):
    """INSERT OR IGNORE, target UPDATE, then whole-source NOT EXISTS GC."""
    if operation not in ("system_prompt", "tool_pin") or (
        payload is not None and type(payload) is not str
    ):
        raise bad()
    result = copy.deepcopy(source)
    prompts = result["prompts"]
    target = next((r for r in result["sessions"] if scalar(r["id"]) == sid), None)
    reference = None
    if payload is not None:
        reference = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if not any(_key(scalar(r["hash"])) == _key(reference) for r in prompts):
            order = max((r["source_row_order"] for r in prompts), default=0) + 1
            if order >= 2**63:
                raise PermanentStoreError(
                    "Original prompt rowid allocation exceeds deterministic range"
                )
            prompts.append(
                dict(source_row_order=order, hash=cell(reference), prompt=cell(payload))
            )
    if target is not None:
        if operation == "system_prompt":
            target.update(system_prompt_hash=cell(reference), system_prompt=cell(None))
        else:
            target["tool_names"] = cell(reference)
    references = {
        _key(scalar(r[k]))
        for r in result["sessions"]
        for k in ("system_prompt_hash", "tool_names")
    }
    result["prompts"] = [
        r
        for r in prompts
        if _key(scalar(r["hash"])) is not None and _key(scalar(r["hash"])) in references
    ]
    result["prompts"].sort(key=lambda r: r["source_row_order"])
    return result


def change(ctx, sid, operation, value):
    ctx.require_writable()
    if ctx.coordination_owner is None:
        raise PermanentStoreError("Physical prompt writes require the existing owner")
    payload = (
        json.dumps(value) if operation == "tool_pin" and value is not None else value
    )
    client = CoordinationClient(ctx.transport, ctx.coordination_owner)
    for attempt in range(4):
        epoch = observation(ctx)["epoch"]
        if epoch is None:
            raise AuthorityRefusal("stale_epoch")
        reply = client.call(PATH + "read", session_id=sid, epoch=epoch)
        revisions, source = prepare(reply)
        planned = reduce(source, sid, operation, payload)
        ctx.require_writable()
        if planned == source:
            return
        try:
            ack = client.call(
                PATH + "replace",
                session_id=sid,
                epoch=epoch,
                expected_revisions=revisions,
                expected_cut=reply["cut"],
                operation=operation,
                payload=payload,
                sessions=planned["sessions"],
                prompts=planned["prompts"],
            )
        except AuthorityRefusal as exc:
            if attempt == 3 or not proven_conflict(exc):
                raise
            continue
        expected = revisions | dict(authority=revisions["authority"] + 1)
        prompt_revision = source["prompt_revision"] + int(
            planned["prompts"] != source["prompts"]
        )
        if (
            type(ack) is not dict
            or ack.keys() != {"revisions", "prompt_revision"}
            or clocks(ack["revisions"]) != expected
            or type(ack["prompt_revision"]) is not int
            or ack["prompt_revision"] != prompt_revision
        ):
            raise bad()
        return
    raise AssertionError("unreachable prompt write retry")
