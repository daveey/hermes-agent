"""Supplementary raw-byte custody for explicit hosted cutover (no database opens)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat


RECEIPT = '.direct-cutover-hosted.json'
SUBDIRECTORY = 'hosted-v1'


def _checked(path: Path) -> os.stat_result:
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('Hosted custody requires canonical non-symlink paths')
    info = path.lstat()
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError('Hosted custody rejects symlinks and special files')
    return info


def _inventory(home: Path, root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for label, directory, prefixes in (
        ('target', home, ('aurora-coordination.db',)),
        ('root', root, ('shared-state.db', 'async-delegations.db')),
    ):
        _checked(directory)
        # glob suppresses scan errors: unavailable inventory is not empty state.
        # Materialize under scandir's context so opening AND iteration errors
        # propagate, and close the handle even after a partial enumeration.
        with os.scandir(directory) as entries:
            names = sorted(entry.name for entry in entries)
        for name in names:
            if name.startswith(prefixes):
                path = directory / name
                if not stat.S_ISREG(_checked(path).st_mode):
                    raise ValueError('Hosted database backups require regular files')
                files[f'{label}/{path.name}'] = path
        tree = directory / 'hosted-room-attachments'
        if tree.exists() or tree.is_symlink():
            if not stat.S_ISDIR(_checked(tree).st_mode):
                raise ValueError('Hosted attachments must be a directory')
            files[f'{label}/hosted-room-attachments'] = tree
            # Walk ourselves: never follow a symlink, including directory links.
            pending = [tree]
            while pending:
                parent = pending.pop()
                for path in sorted(parent.iterdir()):
                    info = _checked(path)
                    files[f'{label}/{path.relative_to(directory).as_posix()}'] = path
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(path)
    return files


def _snapshot(paths, digest):
    result = {}
    for name, path in paths.items():
        info = _checked(path)
        result[name] = ((info.st_dev, info.st_ino, info.st_mode, info.st_size,
                         info.st_mtime_ns, info.st_ctime_ns),
                        digest(path) if stat.S_ISREG(info.st_mode) else None)
    return result


def _write(path: Path, value: dict) -> None:
    with path.open('xb') as stream:
        os.chmod(path, 0o600)
        stream.write((json.dumps(value, sort_keys=True) + '\n').encode())
        stream.flush()
        os.fsync(stream.fileno())


def retain_or_verify(home: Path, root: Path, evidence: Path, identity: str) -> None:
    # Share the strict durability contract; importing here avoids an import cycle.
    from hermes_cli.direct_cutover import digest, sync_custody_path

    _checked(evidence)
    backup = evidence / SUBDIRECTORY
    receipt_path = home / RECEIPT
    binding = dict(version=1, install_id=identity, profile_home=str(home),
                   root_home=str(root), evidence=str(evidence), backup=str(backup))
    # Evidence must not recursively enter either attachment tree.
    for directory in (home, root):
        tree = directory / 'hosted-room-attachments'
        if evidence == tree or tree in evidence.parents:
            raise ValueError('Hosted evidence must not be inside attachment trees')
    if receipt_path.exists() or receipt_path.is_symlink():
        if not stat.S_ISREG(_checked(receipt_path).st_mode):
            raise ValueError('Invalid hosted custody receipt')
        receipt = json.loads(receipt_path.read_text(encoding='utf-8-sig'))
        if any(receipt.get(key) != value for key, value in binding.items()):
            raise ValueError('Hosted custody receipt binding changed')
    else:
        # An interrupted attempt is evidence, never a reusable staging directory.
        backup.mkdir(mode=0o700, exist_ok=False)
        paths = _inventory(home, root)
        before = _snapshot(paths, digest)
        entries = {}
        for name, source in sorted(paths.items()):
            destination = backup / name
            info, sha = before[name]
            if sha is None:
                destination.mkdir(mode=0o700, parents=True, exist_ok=True)
                entries[name] = {'kind': 'directory'}
                continue
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with source.open('rb') as stream, destination.open('xb') as output:
                os.chmod(destination, 0o600)
                shutil.copyfileobj(stream, output)
                output.flush()
                os.fsync(output.fileno())
            if digest(destination) != sha:
                raise ValueError('Hosted backup verification failed')
            entries[name] = dict(kind='file', size=info[3], sha256=sha)
        if before != _snapshot(_inventory(home, root), digest):
            raise ValueError('Hosted state changed during backup; retain evidence and investigate')
        manifest = {**binding, 'entries': entries}
        _write(backup / 'manifest.json', manifest)
        for directory in sorted((p for p in backup.rglob('*') if p.is_dir()), reverse=True):
            sync_custody_path(directory)
        sync_custody_path(backup)
        receipt = {**binding, 'manifest_sha256': digest(backup / 'manifest.json')}
        _write(receipt_path, receipt)

    _verify(backup, receipt_path, binding, receipt, home)


def _verify(backup, receipt_path, binding, receipt, home):
    from hermes_cli.direct_cutover import digest, sync_custody_path

    _checked(backup)
    manifest_path = backup / 'manifest.json'
    if not stat.S_ISREG(_checked(manifest_path).st_mode) or digest(manifest_path) != receipt['manifest_sha256']:
        raise ValueError('Hosted backup manifest changed')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    if any(manifest.get(key) != value for key, value in binding.items()):
        raise ValueError('Hosted backup binding changed')
    entries = manifest['entries']
    for name, expected in entries.items():
        relative = Path(name)
        parts = relative.parts
        if (relative.is_absolute() or '..' in parts or relative.as_posix() != name
                or len(parts) < 2 or parts[0] not in ('target', 'root')
                or not (parts[1] == 'hosted-room-attachments'
                        or (len(parts) == 2 and parts[1].startswith(
                            ('aurora-coordination.db',) if parts[0] == 'target'
                            else ('shared-state.db', 'async-delegations.db'))))):
            raise ValueError('Invalid hosted backup filename')
        path = backup / relative
        info = _checked(path)
        if expected['kind'] == 'directory':
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError('Hosted backup directory changed')
        elif expected['kind'] == 'file':
            if (not stat.S_ISREG(info.st_mode) or info.st_size != expected['size']
                    or digest(path) != expected['sha256']):
                raise ValueError('Hosted backup bytes changed')
            with path.open('rb') as stream:
                os.fsync(stream.fileno())
        else:
            raise ValueError('Invalid hosted backup entry')
    # Reject injected links/files as well as changed declared content.
    expected_paths = {'manifest.json'} | set(entries)
    for name in entries:
        expected_paths.update(str(p) for p in Path(name).parents if str(p) != '.')
    actual_paths = set()
    pending = [backup]
    while pending:
        for path in pending.pop().iterdir():
            info = _checked(path)
            actual_paths.add(path.relative_to(backup).as_posix())
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
    if actual_paths != expected_paths:
        raise ValueError('Hosted backup inventory changed')
    for path in (manifest_path, receipt_path):
        with path.open('rb') as stream:
            os.fsync(stream.fileno())
    for name in sorted(actual_paths, reverse=True):
        path = backup / name
        if path.is_dir():
            sync_custody_path(path)
    sync_custody_path(backup)
    sync_custody_path(home)
