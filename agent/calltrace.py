"""Lossless, local-only canonical JSON call traces (no SDK or serialization dependencies).

One writer owns a session trace; close/reopen is not needed between calls. Reopening
loads dedup and prefix state, and repairs only an incomplete final JSONL line. Complete
corrupt records fail closed. Callers must catch trace errors at the observation boundary.

``record_request(payload, turn=...)`` returns the attempt number; pass that number to
``record_response`` even on failure. ``record_edit`` observes context rewrites without
changing the request delta base. ``rebuild(n)`` verifies canonical JSON, not HTTP whitespace.
Cache points are dictionary ordinals in a sorted-key preorder walk of the entire stripped
payload (including system/tools). Non-default ephemeral controls have parallel
``cache_values`` metadata, so TTLs are lossless without entering the content store.
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import RLock
import time
from typing import Any


def canonical(value: Any) -> bytes:
    """Strict, stable UTF-8 JSON used for every content hash and byte count."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def trace_dir(session_dir: str | Path, *, home: str | Path | None = None,
              working_dir: str | Path | None = None) -> Path:
    """Resolve ``<profile home>/trace/<session>`` outside session and working trees.

    Pass the bound profile home explicitly for nonstandard session layouts. The default
    accepts only ``<home>/sessions/<session>``; it never guesses a global/default profile.
    Refuse an unsafe home instead of silently storing pruned content in the work tree.
    No directories are created by this resolver.
    """
    session = Path(session_dir).expanduser().resolve()
    if home is None:
        if session.parent.name != "sessions":
            raise ValueError("nonstandard session directory requires an explicit profile home")
        home = session.parent.parent
    result = (Path(home).expanduser().resolve() / "trace" / session.name).resolve()
    work = Path(working_dir).resolve() if working_dir is not None else Path.cwd().resolve()
    if result.is_relative_to(work) or result.is_relative_to(session):
        raise ValueError("call trace must be outside the working and session directories")
    return result


def _cache_nodes(value: Any):
    """Walk dictionaries, excluding ephemeral control subtrees from ordinal assignment."""
    if isinstance(value, dict):
        yield value
        for key in sorted(value):
            control = value[key]
            if key == "cache_control" and isinstance(control, dict) and control.get("type") == "ephemeral":
                continue
            yield from _cache_nodes(control)
    elif isinstance(value, list):
        for child in value:
            yield from _cache_nodes(child)


def _strip_cache(value: Any) -> tuple[Any, list[int], list[dict]]:
    stripped = deepcopy(value)
    points, controls = [], []
    for ordinal, node in enumerate(_cache_nodes(stripped)):
        control = node.get("cache_control")
        if isinstance(control, dict) and control.get("type") == "ephemeral":
            points.append(ordinal)
            controls.append(node.pop("cache_control"))
    return stripped, points, controls


def _read_lines(path: Path, *, repair: bool) -> list[dict]:
    if not path.exists():
        return []
    records = []
    with path.open("r+b" if repair else "rb") as stream:
        while line := stream.readline():
            if not line.endswith(b"\n"):
                if repair:
                    stream.seek(-len(line), os.SEEK_CUR)
                    stream.truncate()
                break  # an interrupted append is not a committed record
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError(f"invalid trace record in {path.name}")
            records.append(record)
    return records


def _append(path: Path, record: dict) -> None:
    data = canonical(record) + b"\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as stream:
        stream.write(data)
        stream.flush()


class Trace:
    """Append-only trace for one session; methods are serialized within this instance.

    The session's existing turn lease must exclude other writers. Raw payloads may contain
    secrets: keep these files private, never inject their paths/content into model context.
    """

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = RLock()
        self._failed = False
        self._blobs: dict[str, Any] = {}
        self._requests: dict[int, dict] = {}
        self._sequences: dict[int, list[str]] = {}
        self._previous: list[str] = []
        self._key: str | None = None
        self._n = 0
        for record in _read_lines(self.directory / "blobs.jsonl", repair=True):
            if sha256(canonical(record["v"])).hexdigest() != record["h"]:
                raise ValueError("trace blob sha mismatch")
            self._blobs[record["h"]] = record["v"]
        restore = {"request": self._restore_request, "response": self._restore_response,
                   "edit": self._restore_edit}
        for record in _read_lines(self.directory / "requests.jsonl", repair=True):
            kind = record.get("kind")
            if not isinstance(kind, str) or kind not in restore:
                raise ValueError("unknown trace record kind")
            self._validate_time(record["ts"])
            canonical(record)  # reject non-finite JSON anywhere in a committed record
            restore[kind](record)

    @staticmethod
    def _validate_time(value: Any) -> None:
        if type(value) not in (int, float) or not 0 <= value < float("inf"):
            raise ValueError("invalid trace timestamp or latency")

    def _validate_refs(self, refs: Any) -> None:
        if not isinstance(refs, list):
            raise ValueError("invalid trace blob reference list")
        for ref in refs:
            if not isinstance(ref, str):
                raise ValueError("invalid trace blob reference")
            if ref not in self._blobs:
                raise KeyError(ref)

    def _restore_response(self, record: dict) -> None:
        if not {"n", "ok", "status", "latency_s", "output", "usage", "error"} <= record.keys():
            raise ValueError("incomplete trace response")
        n = record["n"]
        if type(n) is not int or n not in self._requests:
            raise ValueError("response has no matching trace request")
        if type(record["ok"]) is not bool:
            raise ValueError("invalid trace response outcome")
        if record["status"] is not None and type(record["status"]) is not int:
            raise ValueError("invalid trace response status")
        if record["latency_s"] is not None:
            self._validate_time(record["latency_s"])
        self._validate_refs(record["output"])

    def _restore_edit(self, record: dict) -> None:
        if not {"when", "turn", "removed", "added", "after"} <= record.keys():
            raise ValueError("incomplete trace edit")
        if not isinstance(record["when"], str):
            raise ValueError("invalid trace edit timing")
        for field in ("removed", "added", "after"):
            self._validate_refs(record[field])
        if Counter(record["added"]) - Counter(record["after"]):
            raise ValueError("trace edit additions absent from result")

    def _restore_request(self, record: dict) -> None:
        if not {"n", "turn", "frame", "key", "keep", "add", "items", "cache_points",
                "sha", "bytes"} <= record.keys():
            raise ValueError("incomplete trace request")
        n, keep = record["n"], record["keep"]
        if type(n) is not int or n != self._n + 1:
            raise ValueError("non-monotonic trace request number")
        if record["key"] not in ("messages", "input"):
            raise ValueError("invalid trace request key")
        self._validate_refs(record["add"])
        if type(record["items"]) is not int or type(record["bytes"]) is not int:
            raise ValueError("invalid trace item or byte count")
        base = self._previous if record["key"] == self._key else []
        if type(keep) is not int or not 0 <= keep <= len(base):
            raise ValueError("invalid trace prefix length")
        sequence = base[:keep] + record["add"]
        if len(sequence) != record["items"]:
            raise ValueError("trace item count mismatch")
        self._requests[n] = record
        self._sequences[n] = sequence
        self._previous, self._key, self._n = sequence, record["key"], n
        self.rebuild(n)

    def _write(self, filename: str, record: dict) -> None:
        if self._failed:
            raise OSError("call trace disabled after an earlier write failure; reopen to recover")
        try:
            _append(self.directory / filename, record)
        except OSError:
            # A partial line must not be followed by more data from this writer.
            self._failed = True
            raise

    def _blob(self, value: Any) -> str:
        h = sha256(canonical(value)).hexdigest()
        if h not in self._blobs:
            self._write("blobs.jsonl", {"h": h, "v": value})
            self._blobs[h] = deepcopy(value)
        return h

    def record_request(self, payload: dict, *, turn: Any = None) -> int:
        """Record a provider attempt, including retries; return its session-wide number."""
        with self._lock:
            raw = canonical(payload)
            stripped, points, controls = _strip_cache(payload)
            key = "messages" if "messages" in stripped else "input" if "input" in stripped else None
            if key is None or not isinstance(stripped[key], list):
                raise ValueError("trace request requires a messages or input list")
            items = stripped.pop(key)
            hashes = [self._blob(item) for item in items]
            frame = self._blob(stripped)
            keep = 0
            base = self._previous if self._key == key else []
            for old, new in zip(base, hashes):
                if old != new:
                    break
                keep += 1
            record = {"n": self._n + 1, "kind": "request", "ts": time.time(), "turn": turn,
                      "frame": frame, "key": key, "keep": keep, "add": hashes[keep:],
                      "cache_points": points, "items": len(items),
                      "sha": sha256(raw).hexdigest(), "bytes": len(raw)}
            if any(control != {"type": "ephemeral"} for control in controls):
                record["cache_values"] = controls
            self._write("requests.jsonl", record)
            self._restore_request(record)
            return record["n"]

    def rebuild(self, request_n: int) -> dict:
        """Reconstruct an attempt and reject missing blobs, tampering or invalid cache metadata."""
        with self._lock:
            record = self._requests[request_n]
            payload = deepcopy(self._blobs[record["frame"]])
            payload[record["key"]] = [deepcopy(self._blobs[h]) for h in self._sequences[request_n]]
            nodes = list(_cache_nodes(payload))
            points = record["cache_points"]
            controls = record.get("cache_values", [{"type": "ephemeral"} for _ in points])
            if len(controls) != len(points) or len(set(points)) != len(points):
                raise ValueError("invalid trace cache metadata")
            for point, control in zip(points, controls):
                if not isinstance(point, int) or not 0 <= point < len(nodes):
                    raise ValueError("invalid trace cache point")
                nodes[point]["cache_control"] = deepcopy(control)
            raw = canonical(payload)
            if sha256(raw).hexdigest() != record["sha"] or len(raw) != record["bytes"]:
                raise ValueError("rebuilt trace request sha/bytes mismatch")
            return payload

    def record_response(self, n: int, *, ok: bool, status: int | None = None,
                        latency_s: float | None = None, output: list | None = None,
                        usage: Any = None, error: Any = None) -> None:
        """Store JSON output items and outcome against the original attempt number."""
        with self._lock:
            if type(n) is not int or n not in self._requests:
                raise ValueError("response has no matching trace request")
            record = {"n": n, "kind": "response", "ts": time.time(), "ok": ok,
                      "status": status, "latency_s": latency_s,
                      "output": [self._blob(item) for item in (output or [])],
                      "usage": usage, "error": error}
            self._restore_response(record)
            self._write("requests.jsonl", record)

    def record_edit(self, before: list, after: list, *, turn: Any = None,
                    when: str = "prune") -> bool:
        """Record a context rewrite, ignoring cache-only changes; preserve duplicate counts."""
        with self._lock:
            old = [self._blob(_strip_cache(item)[0]) for item in before]
            new = [self._blob(_strip_cache(item)[0]) for item in after]
            if old == new:
                return False
            removed, added = Counter(old) - Counter(new), Counter(new) - Counter(old)
            record = {
                "kind": "edit", "ts": time.time(), "turn": turn, "when": when,
                "removed": list(removed.elements()), "added": list(added.elements()), "after": new,
            }
            self._restore_edit(record)
            self._write("requests.jsonl", record)
            return True
