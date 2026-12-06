"""Explicit Linux home cutover: retain SQLite bytes, initialize CP, probe readiness.

Run with ``hermes --run-module hermes_cli.direct_cutover --help``. This operator
route never changes provider selection, imports history, or restarts processes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import uuid

from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError, configured_url, configured_token
from hermes_cli.aurora_env import load_profile_aurora_env, first_nonempty, URL_ENV_KEYS, TOKEN_ENV_KEYS
from hermes_cli.install_identity import _install_id_file_lock
from persistence import ProfileScope
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PersistenceError
from utils import atomic_write_text

PREFIX = '/v1/coordination/direct-cutover/'
ENSURE = '/v1/coordination/bootstrap/ensure'
MODE = 'initialize_empty_missing_domains_v1'


def canonical(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or str(path.resolve(strict=True)) != value or value.startswith('//'):
        raise ValueError('Home must be an explicitly named, existing canonical absolute directory')
    if not path.is_dir():
        raise ValueError('Home must be a directory')
    return path


def validate_homes(home: str, root_home: str) -> tuple[Path, Path]:
    target, root = canonical(home), canonical(root_home)
    if target != root and target.parent != root / 'profiles':
        raise ValueError('Named home must be root-home or one immediate profile of that root')
    return target, root


def existing_identity(root: Path) -> str | None:
    path = root / 'install_id'
    if path.is_symlink():
        raise ValueError('Symlinked install identity is not supported')
    try:
        value = path.read_text(encoding='utf-8').removesuffix('\n')  # windows-footgun: ok -- literal owner identity, no normalization
    except FileNotFoundError:
        return None
    if re.fullmatch('[0-9a-f]{32}', value) is None:
        raise ValueError('Malformed existing install identity; refusing to regenerate it')
    return value


def digest(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def state_files(home: Path) -> list[Path]:
    paths = sorted(home.glob('state.db*'))
    if any(path.is_symlink() or not path.is_file() for path in paths):
        raise ValueError('state.db* must be regular non-symlink files')
    return paths


def stamp(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def sync_custody_path(directory: Path) -> None:
    """Strictly publish every directory edge, including newly created ancestors.

    The general atomic-write helper intentionally treats directory fsync as
    best-effort. Sole-copy custody cannot: errors here must abort publication.
    Repeat on explicit retry so an interrupted attempt cannot bypass this fence.
    """
    for path in (directory, *directory.parents):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def retain_backup(home: Path, root: Path, evidence: Path) -> tuple[str, Path]:
    """Two stable byte reads and durable copied bytes, never SQLite recovery/import.

    Operators must quiesce writers first. Any changed source/inventory refuses;
    retained copies are deliberately not deleted on refusal.
    """
    if evidence.is_symlink() or not evidence.is_absolute() or evidence.resolve() != evidence:
        raise ValueError('Evidence must be a canonical absolute non-symlink directory')
    if evidence == home or evidence in home.parents:
        raise ValueError('Evidence must not contain the named home')
    evidence.mkdir(mode=0o700, parents=True, exist_ok=False)
    paths = state_files(home)
    before = {path.name: (stamp(path), digest(path)) for path in paths}
    for path in paths:
        destination = evidence / path.name
        with path.open('rb') as source, destination.open('xb') as output:
            os.chmod(destination, 0o600)
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        if digest(destination) != before[path.name][1]:
            raise ValueError('Backup verification failed')
    after = {path.name: (stamp(path), digest(path)) for path in state_files(home)}
    if before != after:
        raise ValueError('SQLite state changed during backup; quiesce writers and retry with new evidence')
    manifest = {'version': 1, 'home': str(home), 'root_home': str(root),
                'files': {name: {'sha256': value[1], 'size': value[0][2]} for name, value in before.items()}}
    manifest_path = evidence / 'manifest.json'
    atomic_write_text(manifest_path, json.dumps(manifest, sort_keys=True)+'\n', fsync_dir=True, mode=0o600)
    sync_custody_path(evidence)
    return digest(manifest_path), manifest_path


def verify_backup(receipt: dict, home: Path, root: Path, evidence: Path) -> None:
    manifest_path = evidence / 'manifest.json'
    if evidence.is_symlink() or manifest_path.is_symlink() or digest(manifest_path) != receipt['backup_sha256']:
        raise ValueError('Retained backup manifest changed')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    if manifest['home'] != str(home) or manifest['root_home'] != str(root):
        raise ValueError('Retained backup belongs to a different home')
    for name, expected in manifest['files'].items():
        if Path(name).name != name or not name.startswith('state.db'):
            raise ValueError('Invalid backup filename')
        path = evidence / name
        if path.is_symlink() or path.stat().st_size != expected['size'] or digest(path) != expected['sha256']:
            raise ValueError('Retained backup bytes changed')


def probe(client, owner: Owner) -> dict:
    result = client.request('POST', PREFIX+'readiness', body=owner.wire())
    if (not isinstance(result, dict) or result.get('ready') is not True
            or any(result.get(key) != value for key, value in owner.wire().items())
            or type(result.get('epoch')) is not int or result['epoch'] < 1
            or not isinstance(result.get('instance_id'), str) or not result['instance_id']):
        raise ValueError('Invalid canonical readiness acknowledgement')
    return result


def initialize(client, *, home: str, root_home: str, evidence: str, allocate_epoch: bool = True,
               initialize_identity: bool = True) -> dict:
    target, root = validate_homes(home, root_home)
    custody = Path(evidence)
    receipt_path = target / '.direct-cutover.json'
    # Shared identity lock also serializes root/profile preparation. No constructor
    # changes, implicit minting, remote epoch override or write replay is involved.
    with _install_id_file_lock(root):
        identity = existing_identity(root)
        if identity is None and not initialize_identity:
            raise ValueError('Existing install identity required; initialize_identity is not authorized')
        replayed = receipt_path.exists()
        if receipt_path.is_symlink():
            raise ValueError('Symlinked initializer receipt')
        if receipt_path.exists():
            receipt = json.loads(receipt_path.read_text(encoding='utf-8-sig'))
            if (receipt['install_id'] != identity or receipt['profile_home'] != str(target)
                    or receipt['evidence'] != str(custody) or receipt['root_home'] != str(root)):
                raise ValueError('Already initialized with different identity or evidence')
            verify_backup(receipt, target, root, custody)
            sync_custody_path(custody)
        else:
            if identity is None and target != root:
                raise ValueError('Initialize the explicitly named root home before its profiles')
            backup_sha, _ = retain_backup(target, root, custody)
            if identity is None:
                identity = uuid.uuid4().hex
                # Exclusive publication: never replace any existing install identity.
                with (root / 'install_id').open('x', encoding='utf-8') as stream:
                    os.chmod(root / 'install_id', 0o600)
                    stream.write(identity+'\n')
                    stream.flush()
                    os.fsync(stream.fileno())
            receipt = dict(install_id=identity, profile_home=str(target), root_home=str(root),
                           evidence=str(custody), backup_sha256=backup_sha, instance_id='direct-cutover:'+uuid.uuid4().hex)
            atomic_write_text(receipt_path, json.dumps(receipt, sort_keys=True)+'\n', fsync_dir=True, mode=0o600)
        # A failed mint fsync can leave valid bytes without a receipt. Existing
        # identity and receipt replay must cross the same strict inode fence;
        # directory durability alone never confirms the retained file contents.
        with (root / 'install_id').open('rb') as stream:
            os.fsync(stream.fileno())
        sync_custody_path(target)
        owner = Owner.existing(root, ProfileScope(profile_dir=target, name='default'))
        body = {**owner.wire(), 'mode': MODE}
        # Hosted/profile and canonical root-shared domains share this ensure.
        # Upgrade old receipts without rewriting their original custody bytes.
        from hermes_cli.direct_cutover_hosted_custody import retain_or_verify
        retain_or_verify(target, root, custody, owner.install_id)
        result = client.request('POST', ENSURE, body=body)
        if (not isinstance(result, dict) or result.get('ready') is not True
                or result.keys() != {*body, 'ready'}
                or any(result.get(key) != value for key, value in body.items())):
            raise ValueError('Unknown initializer acknowledgement; retained receipt permits explicit retry')
        if not allocate_epoch:
            return result
        latest = client.request('POST', '/v1/coordination/runtime/latest', body=owner.wire())
        if (not isinstance(latest, dict) or type(latest.get('revision')) is not int
                or latest['revision'] < 0 or 'epoch' not in latest):
            raise ValueError('Invalid physical runtime observation')
        if latest['epoch'] is None:
            # Ordinary physical allocator, never a remote epoch override. No
            # automatic resend: an unknown outcome is inspected on explicit retry.
            allocated = client.request('POST', '/v1/coordination/runtime/epochs', body={
                **owner.wire(), 'instance_id': receipt['instance_id'], 'expected_revision': latest['revision']})
            if (not isinstance(allocated, dict) or allocated.get('instance_id') != receipt['instance_id']
                    or type(allocated.get('epoch')) is not int or allocated['epoch'] != 1
                    or allocated.get('revision') != latest['revision']+1):
                raise ValueError('Unknown physical epoch allocation acknowledgement')
        readiness = probe(client, owner)
        return {**readiness, 'backup_sha256': receipt['backup_sha256'], 'evidence': str(custody),
                'replayed': replayed}


def configured_client(home: Path, root: Path):
    # Resolve aliases within each source before falling back to the next one.
    # Flattening maps first can pair an override token with a root destination.
    sources = (os.environ, load_profile_aurora_env(home), load_profile_aurora_env(root))
    env = {'HERMES_CONTROL_PLANE_URL': first_nonempty(URL_ENV_KEYS, *sources),
           'HERMES_CONTROL_PLANE_TOKEN': first_nonempty(TOKEN_ENV_KEYS, *sources)}
    url = configured_url(env=env, read_file=True)
    token = configured_token(env=env, read_file=True)
    if not url or not token:
        raise ValueError('Authenticated control plane is required')
    return ControlPlaneClient(url, token=token)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('action', choices=('initialize', 'probe'))
    parser.add_argument('--home', required=True)
    parser.add_argument('--root-home', required=True)
    parser.add_argument('--evidence')
    tokens = list(sys.argv[1:] if argv is None else argv)
    for option in ('--home', '--root-home', '--evidence'):
        if sum(token.split('=', 1)[0] == option for token in tokens) > 1:
            parser.error('duplicate '+option)
    args = parser.parse_args(tokens)
    if args.action == 'initialize' and not args.evidence:
        parser.error('initialize requires --evidence (new durable directory)')
    try:
        target, root = validate_homes(args.home, args.root_home)
        client = configured_client(target, root)
        if args.action == 'initialize':
            result = initialize(client, home=str(target), root_home=str(root), evidence=args.evidence)
        else:
            result = probe(client, Owner.existing(root, ProfileScope(profile_dir=target, name='default')))
        print(json.dumps(result, sort_keys=True))
        return 0
    except (ValueError, OSError, ControlPlaneError, PersistenceError) as exc:
        print(json.dumps({'ready': False, 'error': str(exc)}, sort_keys=True))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
