"""Fail-closed v1 AF_UNIX enrollment. No retries, cancellation or native ownership inference."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
import socket
import time
from collections.abc import Mapping

CUSTODY_ENV = (
    "HERMES_WORKER_CUSTODY_SOCKET", "HERMES_WORKER_CUSTODY_RUN", "HERMES_WORKER_CUSTODY_TOKEN",
)
WORKER_MARKERS = ("HERMES_KANBAN_RUN_ID", "HERMES_WORKER_RUN_ID", "HERMES_CONTROL_PLANE_RUN_ID")
WORKER_LABEL_PREFIX = "com.nousresearch.hermes.worker-runtime."
_MAX_BYTES = 65536
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")


class CustodyRefusal(RuntimeError):
    """Unknown or refused custody must never become a legacy/direct-child fallback."""


def preserve_custody_env(source: Mapping[str, str], target: dict[str, str]) -> None:
    """Carry launch custody, including partial/empty contracts, across profile/env scrubbing.

    Target profile secrets cannot replace the invoking run's capability or hide a missing key.
    """
    for key in (*CUSTODY_ENV, *WORKER_MARKERS):
        target.pop(key, None)
        if key in source:
            target[key] = source[key]


@dataclass(frozen=True)
class WorkerCustody:
    path: str
    run_id: str
    token: str = field(repr=False)

    def exchange(self, op: str, *, target: str, nonce: str, deadline: float | None,
                 enrollment: str | None = None, sequence: int | None = None) -> tuple[str, int]:
        request: dict = dict(version=1, op=op, run_id=self.run_id, token=self.token, target=target, nonce=nonce)
        if enrollment is not None:
            request.update(enrollment=enrollment, sequence=sequence)
        reply = _exchange(self.path, request, deadline)
        identity = reply.get("enrollment")
        seq = reply.get("sequence")
        if (type(reply.get("version")) is not int or reply["version"] != 1 or reply.get("ok") is not True
                or reply.get("target") != target or reply.get("nonce") != nonce
                or not isinstance(identity, str) or _HEX32.fullmatch(identity) is None
                or type(seq) is not int or seq <= 0
                or (enrollment is not None and (identity != enrollment or seq != sequence))):
            raise CustodyRefusal("worker custody reply refused or mismatched")
        return identity, seq


def worker_custody(env: Mapping[str, str]) -> WorkerCustody | None:
    """Absence is legacy only when neither contract keys nor worker run markers are present."""
    if not any(key in env for key in (*CUSTODY_ENV, *WORKER_MARKERS)):
        return None
    values = [env.get(key) for key in CUSTODY_ENV]
    if not all(isinstance(value, str) and value for value in values):
        raise CustodyRefusal("worker custody requires socket, run and token")
    path, run_id, token = (env[key] for key in CUSTODY_ENV)
    if not os.path.isabs(path) or "\0" in path:
        raise CustodyRefusal("worker custody socket must be absolute")
    return WorkerCustody(path, run_id, token)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate custody reply key")
        result[key] = value
    return result


def _exchange(path: str, request: dict, deadline: float | None) -> dict:
    end = min(deadline, time.monotonic() + 5) if deadline is not None else time.monotonic() + 5

    def budget() -> float:
        left = end - time.monotonic()
        if left <= 0:
            raise CustodyRefusal("worker custody deadline exhausted; outcome unknown")
        return left

    try:
        payload = json.dumps(request, separators=(",", ":"), ensure_ascii=True).encode("utf-8") + b"\n"
        if len(payload) > _MAX_BYTES:
            raise CustodyRefusal("worker custody request too large")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(budget())
            peer.connect(path)
            peer.settimeout(budget())
            peer.sendall(payload)
            data = bytearray()
            while b"\n" not in data:
                peer.settimeout(budget())
                chunk = peer.recv(min(4096, _MAX_BYTES + 1 - len(data)))
                if not chunk:
                    raise CustodyRefusal("worker custody reply incomplete; outcome unknown")
                data.extend(chunk)
                if len(data) > _MAX_BYTES:
                    raise CustodyRefusal("worker custody reply too large")
        if not data.endswith(b"\n") or data.count(b"\n") != 1:
            raise CustodyRefusal("worker custody reply must be one JSON line")
        reply = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
        if not isinstance(reply, dict):
            raise CustodyRefusal("worker custody reply must be an object")
        return reply
    except (OSError, ValueError, RecursionError):
        # Do not echo provider bytes, socket paths, capabilities or run metadata.
        raise CustodyRefusal("worker custody transport or malformed reply; outcome unknown") from None
