"""Preserve explicitly declared lifecycle artifacts before releasing an Aurora run."""
from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
from pathlib import Path
import stat
from typing import Any, Mapping

from hermes_cli.aurora_kanban_common import lease_creds

MAX_ARTIFACT_BYTES = 25 * 1024 * 1024


def _open_source(source: Path) -> int:
    """Pin each resolved directory component; never follow a replacement symlink."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if os.open not in os.supports_dir_fd:
        return os.open(source, flags)
    directory_flags = flags | os.O_DIRECTORY
    directory = os.open(source.anchor, directory_flags)
    try:
        for part in source.parts[1:-1]:
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(source.name, flags, dir_fd=directory)
    finally:
        os.close(directory)


def preserve_artifacts(
    artifacts: Any, *, cli: Any, tid: str, default_tid: str,
    actor: str, env: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Upload bytes, not worker-local paths. Any failure prevents lifecycle settlement.

    Validate the entire declaration before the first upload. Uploads that succeed
    before a later network failure remain durable; retrying may add duplicates,
    but must never release the run without all its evidence.
    """
    if artifacts is None:
        return []
    if not isinstance(artifacts, list) or any(not isinstance(p, str) or not p.strip() for p in artifacts):
        raise ValueError("artifacts must be a list of non-blank file paths")
    from gateway.platforms.base import validate_media_delivery_path

    sources: dict[Path, os.stat_result] = {}
    for item in artifacts:
        path = Path(item).expanduser()
        if not path.is_absolute() or not path.is_file():
            raise ValueError(f"declared artifact is unavailable or not an absolute regular file: {item}")
        source = path.resolve(strict=True)
        expected = source.stat()
        safe = validate_media_delivery_path(str(source))
        if not safe:
            raise ValueError(f"declared artifact is denied by the delivery policy: {item}")
        if Path(safe) != source:
            raise ValueError(f"declared artifact changed during validation: {item}")
        if expected.st_size > MAX_ARTIFACT_BYTES:
            raise ValueError(f"declared artifact exceeds the {MAX_ARTIFACT_BYTES}-byte limit: {item}")
        sources.setdefault(source, expected)

    run_id, lease_token = lease_creds(tid, default_tid, env)
    attachments = []
    for source, expected in sources.items():
        try:
            descriptor = _open_source(source)
            with os.fdopen(descriptor, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if not stat.S_ISREG(opened.st_mode):
                    raise ValueError(f"declared artifact is not a regular file: {source}")
                if (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino):
                    raise ValueError(f"declared artifact changed after validation: {source}")
                raw = stream.read(MAX_ARTIFACT_BYTES + 1)
        except OSError as exc:
            raise ValueError(f"could not preserve declared artifact {source}: {exc}") from exc
        if len(raw) > MAX_ARTIFACT_BYTES:
            raise ValueError(f"declared artifact grew beyond the {MAX_ARTIFACT_BYTES}-byte limit: {source}")
        payload = {
            "filename": source.name,
            "content_type": mimetypes.guess_type(source.name)[0] or "application/octet-stream",
            "data_base64": base64.b64encode(raw).decode("ascii"),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "uploaded_by": actor,
        }
        if run_id and lease_token:
            payload.update(run_id=run_id, lease_token=lease_token)
        response = cli.upload_attachment(tid, payload)
        attachments.append(response["attachment"])
    return attachments
