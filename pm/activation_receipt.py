"""Process-local activation outcome, not dependency/content/.pth correctness proof.

The digest identifies the selected path spelling (UTF-8, surrogatepass), without
resolving or reading it. Overlapping/recursive activations cannot establish a
single selection. Fork children must establish their own receipt.
"""
import hashlib
import os
import threading
import time

_receipt = None
_sequence = 0
_active = 0
_overlap = False
_lock = threading.Lock()


def _after_fork():
    global _receipt, _sequence, _active, _overlap, _lock
    _lock = threading.Lock()
    _receipt, _sequence, _active, _overlap = None, 0, 0, False


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def begin():
    global _receipt, _sequence, _active, _overlap
    with _lock:
        _sequence += 1
        _overlap = _overlap or _active > 0
        _active += 1
        _receipt = {"pid": os.getpid(), "sequence": _sequence,
                    "state": "in_progress", "completed": False,
                    "monotonic_ns": time.monotonic_ns()}
        return os.getpid(), _sequence


def finish(token, state, selected=None):
    global _receipt, _active, _overlap
    # Hash only AFTER all activation side effects returned. No path resolution.
    digest = (hashlib.sha256(str(selected).encode("utf-8", "surrogatepass")).hexdigest()
              if state == "activated" and selected is not None else None)
    with _lock:
        if token[0] != os.getpid():
            return
        _active -= 1
        if _overlap:
            state, digest = ("in_progress" if _active else "overlapping_activation"), None
        _receipt = {"pid": os.getpid(), "sequence": _sequence,
                    "state": state, "completed": state == "activated" and digest is not None,
                    "monotonic_ns": time.monotonic_ns()}
        if digest is not None:
            _receipt["selected_site_path_sha256"] = digest
        if not _active:
            _overlap = False


def observation():
    with _lock:
        if _receipt is None or _receipt["pid"] != os.getpid():
            return {"state": "unknown", "completed": False}
        return dict(_receipt)
