"""Exercise the cutover executable with local Git remotes and isolated host adapters."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from ruamel.yaml import YAML

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "hermes-bootstrap-host"


def command(*args, **kwargs):
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, check=True, **kwargs).stdout.strip()


def git(repo, *args):
    return command("git", "-C", repo, *args)


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def tree_bytes(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file() and ".git" not in p.parts}


@pytest.fixture
def host(tmp_path):
    source = tmp_path / "remote"
    source.mkdir()
    git(source, "init", "-b", "realign/upstream-v2")
    git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "--allow-empty", "-m", "old")
    old = git(source, "rev-parse", "HEAD")
    (source / "generation").write_text("new", encoding="utf-8")
    (source / "hermes_bootstrap.py").write_text("", encoding="utf-8")
    (source / "hermes_cli").mkdir()
    (source / "hermes_cli/__init__.py").write_text("", encoding="utf-8")
    (source / "hermes_cli/plugins.py").write_text(
        "class Manager:\n _plugins = {}\n def discover_and_load(self): pass\n"
        "def get_plugin_manager(): return Manager()\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-m", "target")
    target = git(source, "rev-parse", "HEAD")
    home = tmp_path / "home"
    home.mkdir()
    repo = home / "hermes-agent"
    command("git", "clone", source, repo)
    git(repo, "checkout", "--detach", old)
    # Real managed wrapper shape: no local .venv, supports the runtime-module boundary.
    launcher = repo / ".hermes/bin/hermes"
    executable(launcher, "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$TEST_CALLS\"\n"
               "if [ \"${TEST_IMPORT_FAILURE:-}\" = 1 ]; then printf 'ModuleNotFoundError: fixture\\n' >&2; exit 1; fi\n"
               f"if [ \"$1\" = --print-runtime-command ]; then printf '%s\\n' '{json.dumps([sys.executable])}'; fi\n")
    git(repo, "config", "core.excludesFile", str(tmp_path / "ignore"))
    (tmp_path / "ignore").write_text(".hermes/\n", encoding="utf-8")
    config = home / "config.yaml"
    config.write_text("# preserve this comment\ncontrol_plane:\n  url: https://control.example.com\n  token_env: FIXTURE_TOKEN\n"
                      "pool_llm:\n  base_url: https://inference.example.com\nmodel: class:deep\n"
                      "updates:\n  fork_merge_upstream: true\nplugins:\n"
                      "  enabled: [session-panel, throughput, pool-llm, busy-tree-guard]\n"
                      "  disabled: [coach]\nunrelated: unchanged\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    executable(bin_dir / "systemctl", f"#!{sys.executable}\n" +
               "import os,sys,json\nfrom pathlib import Path\n"
               "a=sys.argv[1:]; p=Path(os.environ['TEST_SERVICE_STATE']); s=json.loads(p.read_text()) if p.exists() else {}\n"
               "if 'daemon-reload' in a: sys.exit(0)\n"
               "key=('user:' if '--user' in a else 'system:')+next(x for x in a if x.endswith(('.timer','.service')))\n"
               "with open(os.environ['TEST_CALLS'],'a') as f: f.write('systemctl '+' '.join(a)+'\\n')\n"
               "if 'show' in a: print('loaded')\n"
               "elif 'disable' in a:\n s[key]='disabled'; p.write_text(json.dumps(s))\n"
               "elif 'is-enabled' in a: print(s.get(key,'enabled')); sys.exit(1 if key in s else 0)\n"
               "elif 'is-active' in a: print('inactive' if key in s else 'active'); sys.exit(3 if key in s else 0)\n")
    executable(bin_dir / "launchctl", f"#!{sys.executable}\n" +
               "import os,sys\nfrom pathlib import Path\n"
               "p=Path(os.environ['TEST_SERVICE_STATE'])\n"
               "with open(os.environ['TEST_CALLS'],'a') as f: f.write('launchctl '+' '.join(sys.argv[1:])+'\\n')\n"
               "if sys.argv[1]=='print-disabled': print(chr(34)+'com.daveey.hermes-sync'+chr(34)+' => true'); sys.exit(0)\n"
               "if sys.argv[1]=='print': sys.exit(1 if p.exists() else 0)\n"
               "if sys.argv[1]=='bootout': p.write_text('unloaded')\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(('HERMES_', 'POOL_LLM_'))}
    env.update(HOME=str(tmp_path), HERMES_HOME=str(home), HERMES_BIN=str(launcher),
               XDG_CONFIG_HOME=str(tmp_path / "config"), XDG_RUNTIME_DIR=str(tmp_path / "run"),
               PATH=str(bin_dir) + os.pathsep + os.environ['PATH'],
               TEST_CALLS=str(tmp_path / "calls"), TEST_SERVICE_STATE=str(tmp_path / "services"))
    return {"source": source, "home": home, "repo": repo, "env": env, "target": target, "old": old,
            "config": config, "launcher": launcher, "tmp": tmp_path}


def bootstrap(host, *args, role=None):
    role = role or ("mac-mini" if sys.platform == "darwin" else "worker")
    return subprocess.run([sys.executable, str(SCRIPT), "--role", role, "--ref", host['target'], *args],
                          env=host['env'], capture_output=True, text=True, timeout=30, check=False)


@pytest.mark.platforms("posix")
def test_dry_run_is_readonly_including_git_and_services(host):
    before = tree_bytes(host['tmp'])
    head = git(host['repo'], "rev-parse", "HEAD")
    result = bootstrap(host, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "DRY RUN" in result.stdout
    assert tree_bytes(host['tmp']) == before
    assert git(host['repo'], "rev-parse", "HEAD") == head
    assert not Path(host['env']['TEST_CALLS']).exists()
    assert not (host['home'] / '.bootstrap-host.lock').exists()


@pytest.mark.platforms("posix")
def test_staged_cutover_is_idempotent_and_backup_is_restorable(host):
    original = host['config'].read_bytes()
    wrapper = host['launcher'].read_bytes()
    backups = host['tmp'] / "private backups"
    first = bootstrap(host, "--backup-dir", str(backups))
    assert first.returncode == 0, first.stderr
    assert git(host['repo'], "rev-parse", "HEAD") == host['target']
    assert subprocess.run(["git", "-C", str(host["repo"]), "symbolic-ref", "-q", "HEAD"], capture_output=True, check=False).returncode == 1
    cfg = YAML().load(host['config'])
    assert cfg['control_plane'] == {'url': 'https://control.example.com', 'token_env': 'FIXTURE_TOKEN'}
    assert cfg['pool_llm']['base_url'] == 'https://inference.example.com'
    assert cfg['model'] == {'default': 'class:deep', 'provider': 'pool-llm'}
    assert cfg['updates']['fork_merge_upstream'] is False
    assert cfg['unrelated'] == 'unchanged'
    assert cfg['plugins']['enabled'] == ['busy-tree-guard', 'pool-llm']
    assert set(cfg['plugins']['disabled']) == {'session-panel', 'throughput', 'coach'}
    assert b'# preserve this comment' in host['config'].read_bytes()
    backup, = backups.iterdir()
    metadata = json.loads((backup / 'manifest.json').read_text())
    assert metadata['head'] == host['old']
    assert dt.datetime.fromisoformat(metadata['retain_until']) - dt.datetime.fromisoformat(metadata['created_at']) >= dt.timedelta(days=7)
    assert (backup / 'config.yaml').read_bytes() == original
    assert (backup.stat().st_mode & 0o077) == 0
    restored = host['tmp'] / 'restored'
    command('git', 'clone', backup / 'checkout.bundle', restored)
    assert git(restored, 'rev-parse', 'HEAD') == host['old']
    frozen = tree_bytes(backups)
    config_after = host['config'].read_bytes()
    second = bootstrap(host, '--backup-dir', str(backups))
    assert second.returncode == 0, second.stderr
    assert tree_bytes(backups) == frozen
    assert host['config'].read_bytes() == config_after
    assert host['launcher'].read_bytes() == wrapper
    assert not (host['repo'] / '.venv').exists()
    calls = Path(host['env']['TEST_CALLS']).read_text()
    assert '--print-runtime-command' in calls
    if sys.platform == 'darwin':
        assert 'launchctl disable' in calls
        assert calls.count('launchctl bootout') == 1
    else:
        state = json.loads(Path(host['env']['TEST_SERVICE_STATE']).read_text())
        assert len(state) == 12
        assert all(v == 'disabled' for v in state.values())
        assert 'hermes-hub-watch.service' in calls


@pytest.mark.platforms('linux')
def test_hub_disables_its_timers_only(host):
    result = bootstrap(host, role='hub')
    assert result.returncode == 0, result.stderr
    calls = Path(host['env']['TEST_CALLS']).read_text()
    assert 'hermes-core-update-poll.timer' in calls
    assert 'hermes-worker-core-rollout.timer' in calls
    assert 'hermes-hub-sync.timer' not in calls


@pytest.mark.parametrize('problem', ['dirty', 'invalid-config', 'missing-url'])
@pytest.mark.platforms("posix")
def test_preflight_failure_does_not_modify_host(host, problem):
    if problem == 'dirty':
        (host['repo'] / 'local-edit').write_text('keep', encoding='utf-8')
    elif problem == 'invalid-config':
        host['config'].write_text('plugins: [wrong]\n', encoding='utf-8')
    else:
        host['config'].write_text('model: auto\n', encoding='utf-8')
    before = tree_bytes(host['tmp'])
    result = bootstrap(host, '--dry-run')
    assert result.returncode != 0
    assert tree_bytes(host['tmp']) == before
    assert not Path(host['env']['TEST_CALLS']).exists()


@pytest.mark.platforms("posix")
def test_runtime_failure_keeps_rollback_and_does_not_publish_success(host):
    host['env']['TEST_IMPORT_FAILURE'] = '1'
    result = bootstrap(host)
    assert result.returncode != 0
    assert 'ModuleNotFoundError' in result.stderr
    backup, = (host['home'] / 'backups/host-cutover').iterdir()
    assert json.loads((backup / 'manifest.json').read_text())['head'] == host['old']
    assert not (host['home'] / 'bootstrap-host.json').exists()
    frozen = tree_bytes(backup)
    host['env'].pop('TEST_IMPORT_FAILURE')
    retry = bootstrap(host)
    assert retry.returncode == 0, retry.stderr
    assert tree_bytes(backup) == frozen
    assert list((host['home'] / 'backups/host-cutover').iterdir()) == [backup]
    assert json.loads((host['home'] / 'bootstrap-host.json').read_text())['backup'] == str(backup)


@pytest.mark.platforms("posix")
def test_environment_urls_and_token_name_without_secret_persistence(host):
    host['env'].update(HERMES_CONTROL_PLANE_URL='https://override.example.com/',
                       HERMES_POOL_LLM_BASE_URL='https://router.example.com/',
                       HERMES_CP_API_TOKEN='fixture-secret-not-for-config')
    result = bootstrap(host)
    assert result.returncode == 0, result.stderr
    cfg = YAML().load(host['config'])
    assert cfg['control_plane']['url'] == 'https://override.example.com'
    assert cfg['pool_llm']['base_url'] == 'https://router.example.com'
    assert cfg['control_plane']['token_env'] == 'FIXTURE_TOKEN'
    assert 'fixture-secret-not-for-config' not in host['config'].read_text()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("use_branch", [False, True])
def test_fetches_remote_commits_absent_from_local_checkout(host, use_branch):
    source = host['source']
    git(source, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.com',
        'commit', '--allow-empty', '-m', 'remote advanced')
    latest = git(source, 'rev-parse', 'HEAD')
    host['target'] = 'realign/upstream-v2' if use_branch else latest
    result = bootstrap(host)
    assert result.returncode == 0, result.stderr
    assert git(host['repo'], 'rev-parse', 'HEAD') == latest


@pytest.mark.platforms("posix")
def test_config_symlink_and_launcher_symlink_are_preserved(host):
    original = host['config']
    linked = host['tmp'] / 'linked-config.yaml'
    original.rename(linked)
    original.symlink_to(linked)
    launcher = host['launcher']
    underlying = launcher.with_name('real-launcher')
    launcher.rename(underlying)
    launcher.symlink_to(underlying.name)
    result = bootstrap(host)
    assert result.returncode == 0, result.stderr
    assert original.is_symlink()
    assert launcher.is_symlink()
    assert YAML().load(linked)['model']['provider'] == 'pool-llm'
