"""Release source identity is independent of its PM environment identity."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from hermes_cli import process_identity as pi
from hermes_cli import shared_profile_warning as warning
from pm.environments import install_key


def git(root, *args):
    return subprocess.run(
        ['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
         '-c', 'commit.gpgsign=false', '-C', str(root), *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def release(tmp_path):
    root = tmp_path / 'install'
    root.mkdir()
    git(root, 'init', '-q')
    git(root, 'commit', '--allow-empty', '-qm', 'fixture')
    tree = tmp_path / 'slot'
    git(root, 'worktree', 'add', '--detach', str(tree))
    return root, tree


def bind(root, tree):
    (tree / '.always-on-process-install.json').write_text(json.dumps({
        'version': 1, 'source_root': str(tree.resolve()), 'install_root': str(root.resolve()),
    }), encoding='utf-8')


def test_bound_release_shares_process_identity_not_pm_identity(release, monkeypatch, tmp_path):
    root, tree = release
    bind(root, tree)
    from hermes_cli import _startup_fast
    monkeypatch.setattr(_startup_fast, 'project_root_str', lambda: str(tree))
    assert pi.install_id() == pi.install_id(tree) == pi.install_id(root)
    assert install_key(tree) != install_key(root)
    monkeypatch.setattr(warning, 'ledger_entries', lambda **kw: [
        {'install': pi.install_id(root), 'hermes_home': warning.hermes_home_key(tmp_path)},
    ])
    assert warning.shared_profile_warning(home=tmp_path) == ''
    sibling = tmp_path / 'sibling'
    git(root, 'worktree', 'add', '--detach', str(sibling))
    assert pi.install_id(sibling) != pi.install_id(root)
    monkeypatch.setattr(warning, 'ledger_entries', lambda **kw: [
        {'install': pi.install_id(sibling), 'hermes_home': warning.hermes_home_key(tmp_path)},
    ])
    assert 'Another Hermes installation' in warning.shared_profile_warning(home=tmp_path)


@pytest.mark.parametrize('damage', ['missing', 'json', 'list', 'version', 'relative', 'copied', 'foreign', 'attached'])
def test_unproven_binding_keeps_source_identity(release, tmp_path, damage):
    root, tree = release
    before = pi.install_id(tree)
    bind(root, tree)
    path = tree / '.always-on-process-install.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    foreign = tmp_path / 'foreign'
    foreign.mkdir()
    git(foreign, 'init', '-q')
    def write(**updates):
        path.write_text(json.dumps({**data, **updates}), encoding='utf-8')
    actions = {
        'missing': path.unlink,
        'json': lambda: path.write_text('{', encoding='utf-8'),
        'list': lambda: path.write_text('[]', encoding='utf-8'),
        'attached': lambda: git(tree, 'switch', '-c', 'ordinary-worktree'),
        'version': lambda: write(version=2),
        'relative': lambda: write(install_root='install'),
        'copied': lambda: write(source_root=str(tmp_path / 'other-slot')),
        'foreign': lambda: write(install_root=str(foreign)),
    }
    actions[damage]()
    assert pi.install_id(tree) == before
    assert pi.install_id(tree) != pi.install_id(root)
