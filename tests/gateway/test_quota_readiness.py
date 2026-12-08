"""Raw launch jobs must not bypass an armed quota-home CP promise."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from gateway import quota_readiness as gate


@pytest.mark.platforms('linux')
def test_normal_linux_bundle_publication_runs_actual_helper(quota_home):
    source = helper(quota_home)
    bundle = quota_home.parent / '.local/lib/hermes-github-quota' / ('a' * 64)
    bundle.mkdir(parents=True)
    bundle.chmod(0o755)
    target = bundle / 'github_quota.py'
    target.write_bytes(source.read_bytes())
    target.chmod(0o644)
    sibling = bundle / 'quota_retirement.py'
    sibling.write_text('# owned fixture sibling\n')
    sibling.chmod(0o644)
    source.unlink()
    source.symlink_to(target)
    assert gate.installed_readiness_helper(quota_home) == target
    assert gate.enforce_quota_readiness()['cp_read_verified'] is True
    sibling.unlink()
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()
    sibling.symlink_to(target)
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()
    sibling.unlink()
    sibling.write_text('# owned fixture sibling\n')
    sibling.chmod(0o666)
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()


@pytest.mark.platforms('linux')
@pytest.mark.parametrize('digest', ['foreign', 'A' * 64, '0' * 63])
def test_noncanonical_bundle_link_refuses(quota_home, digest):
    bundle = quota_home.parent / '.local/lib/hermes-github-quota' / digest
    bundle.mkdir(parents=True)
    target = bundle / 'github_quota.py'
    target.write_text('raise AssertionError("must not execute")\n')
    (quota_home / 'bin/github_quota.py').symlink_to(target)
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()



@pytest.fixture
def quota_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / '.bb-hermes'))
    root = tmp_path / '.hermes'
    (root / 'bin').mkdir(parents=True)
    (root / 'github-quota-cp-required.json').write_text('{}')
    return root


def helper(root, *, proof=None, exit_code=0):
    if proof is None:
        proof = dict(version=1, backend='aurora', home=str(root),
                     path=str(root / 'logs/github-quota/audit.sqlite'), cp_read_verified=True)
    source = root / 'bin/github_quota.py'
    source.write_text('import sys\nassert sys.argv[1:] == ["--gateway-readiness"]\n'
                      + 'print(' + repr(json.dumps(proof)) + ')\nraise SystemExit(' + str(exit_code) + ')\n')
    return source


def test_unarmed_has_no_helper_or_subprocess_requirement(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('unarmed spawn'))
    assert gate.enforce_quota_readiness() is None


def test_physical_quota_root_not_gateway_configuration(quota_home):
    helper(quota_home)
    assert gate.enforce_quota_readiness()['home'] == str(quota_home)


@pytest.mark.parametrize('proof', [None, [], {}, {'version': True},
    {'version': 1, 'backend': 'sqlite'}, {'version': 1, 'backend': 'aurora', 'cp_read_verified': 1}])
def test_invalid_proofs_refuse(quota_home, proof):
    source = helper(quota_home)
    source.write_text('print(' + repr(json.dumps(proof)) + ')\n')
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()


@pytest.mark.parametrize('field,value', [('home', '/foreign'), ('path', '/foreign'),
    ('backend', 'sqlite'), ('version', True), ('cp_read_verified', 1)])
def test_adjacent_valid_fields_cannot_mask_rejection(quota_home, field, value):
    proof = dict(version=1, backend='aurora', home=str(quota_home),
                 path=str(quota_home / 'logs/github-quota/audit.sqlite'), cp_read_verified=True)
    proof[field] = value
    helper(quota_home, proof=proof)
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()


def test_absent_failed_symlinked_helper_and_broken_promise_refuse(quota_home):
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()
    source = helper(quota_home, exit_code=75)
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()
    source.unlink()
    source.symlink_to(quota_home / 'missing')
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()
    source.unlink()
    helper(quota_home)
    promise = quota_home / 'github-quota-cp-required.json'
    promise.unlink()
    promise.symlink_to(quota_home / 'missing')
    # The core does not interpret readiness: the owned helper must reject the
    # broken promise. It is still invoked, never silently treated as unarmed.
    source.write_text('raise SystemExit(75)\n')
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()


@pytest.mark.parametrize('exit_code,stdout_chars', [(75, 0), (0, 131073), (-9, 12)])
def test_failed_helper_preserves_bounded_redacted_cause(quota_home, monkeypatch, exit_code, stdout_chars):
    helper(quota_home)
    # Redact before taking the tail: the credential begins outside the retained
    # window, and even an operator's redaction opt-out must not expose it.
    monkeypatch.setenv('HERMES_REDACT_SECRETS', 'false')
    secret = 'very-private-' + 'x' * 3000
    stderr = ('prefix-not-retained\n' + '界' * 900 + '\nAuthorization: Bearer ' + secret
              + '\npostgresql://operator:db-password@example.com/db?token=query-secret'
              + '\nDenied: CP read unavailable\x1b[31m\x00')
    result = subprocess.CompletedProcess([], exit_code, '界' * stdout_chars, stderr)
    monkeypatch.setattr(gate.subprocess, 'run', lambda *a, **k: result)
    with pytest.raises(gate.QuotaReadinessRefusal) as caught:
        gate.enforce_quota_readiness()
    message = str(caught.value)
    assert f'exit_code={exit_code}' in message
    assert f'stdout_chars={stdout_chars}' in message
    assert f'stdout_bytes={len(result.stdout.encode("utf-8"))}' in message
    assert f'stderr_bytes={len(stderr.encode("utf-8"))}' in message
    tail = message.split('stderr_tail=', 1)[1]
    assert len(tail.encode('utf-8')) <= 2048
    assert 'Denied: CP read unavailable' in tail
    assert 'prefix-not-retained' not in tail
    assert all(char.isprintable() for char in tail)
    assert 'very-private' not in message and 'x' * 20 not in message
    assert 'db-password' not in message and 'query-secret' not in message


def test_short_helper_stderr_is_redacted_without_losing_error(quota_home, monkeypatch):
    source = helper(quota_home)
    source.write_text('import sys\nprint("Authorization: Bearer opaque-private-value", file=sys.stderr)\n'
                      'print("postgresql://operator:db-password@example.com/db?token=query-secret", file=sys.stderr)\n'
                      'print("Denied: authority unreachable", file=sys.stderr)\nraise SystemExit(75)\n')
    monkeypatch.setenv('HERMES_REDACT_SECRETS', 'false')
    with pytest.raises(gate.QuotaReadinessRefusal) as caught:
        gate.enforce_quota_readiness()
    message = str(caught.value)
    assert 'exit_code=75' in message and 'stdout_bytes=0' in message
    assert 'Denied: authority unreachable' in message
    for secret in ('opaque-private-value', 'db-password', 'query-secret'):
        assert secret not in message


@pytest.mark.parametrize('stdout_chars', [131072, 131073])
def test_output_character_limit_and_successful_stderr_are_unchanged(quota_home, monkeypatch, stdout_chars):
    helper(quota_home)
    proof = dict(version=1, backend='aurora', home=str(quota_home),
                 path=str(quota_home / 'logs/github-quota/audit.sqlite'), cp_read_verified=True,
                 detail='界')
    stdout = json.dumps(proof, ensure_ascii=False).ljust(stdout_chars)
    result = subprocess.CompletedProcess([], 0, stdout, 'Denied: incidental stderr')
    monkeypatch.setattr(gate.subprocess, 'run', lambda *a, **k: result)
    if stdout_chars == 131072:
        assert gate.enforce_quota_readiness() == proof
    else:
        with pytest.raises(gate.QuotaReadinessRefusal, match='exit_code=0'):
            gate.enforce_quota_readiness()


def test_empty_stderr_still_preserves_exit_and_sizes(quota_home, monkeypatch):
    helper(quota_home)
    result = subprocess.CompletedProcess([], 75, '', '')
    monkeypatch.setattr(gate.subprocess, 'run', lambda *a, **k: result)
    with pytest.raises(gate.QuotaReadinessRefusal) as caught:
        gate.enforce_quota_readiness()
    assert str(caught.value).endswith(
        'exit_code=75 stdout_chars=0 stdout_bytes=0 stderr_bytes=0 stderr_tail=')


def test_durable_intent_does_not_fall_back_when_promise_removed(quota_home):
    (quota_home / 'github-quota-cp-required.json').unlink()
    intent = quota_home / 'logs/github-quota/audit.sqlite.exclusive-intent.json'
    intent.parent.mkdir(parents=True)
    intent.write_text('{}')
    helper(quota_home, exit_code=75)
    with pytest.raises(gate.QuotaReadinessRefusal):
        gate.enforce_quota_readiness()


def test_real_raw_child_cannot_reach_work_under_failed_gate(quota_home):
    helper(quota_home, exit_code=75)
    marker = quota_home / 'work'
    root = str(Path(__file__).resolve().parents[2])
    script = ('import sys,pathlib; sys.path.insert(0,' + repr(root) + '); '
              'from gateway.quota_readiness import enforce_quota_readiness; '
              'enforce_quota_readiness(); pathlib.Path(' + repr(str(marker)) + ').touch()')
    result = subprocess.run([sys.executable, '-I', '-B', '-c', script],
                            capture_output=True, text=True, encoding='utf-8', timeout=10, check=False)
    assert result.returncode != 0 and not marker.exists()
    assert 'QuotaReadinessRefusal' in result.stderr


def test_shared_runtime_funnel_refuses_before_config_runner_or_takeover(quota_home, monkeypatch):
    from gateway import run_bootstrap
    helper(quota_home, exit_code=75)
    monkeypatch.setattr(run_bootstrap, '_refuse_profile_run_elsewhere',
                        lambda: pytest.fail('passed admission gate'))
    with pytest.raises(gate.QuotaReadinessRefusal):
        asyncio.run(run_bootstrap._start_gateway_runtime(replace=True, force=True))
