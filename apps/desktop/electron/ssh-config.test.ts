import assert from 'node:assert/strict'
import path from 'node:path'

import { test, vi } from 'vitest'

import { execText } from './backend-claim'
import {
  isRetryableRemoteBootFailure,
  isSshClientFailedBootFailure,
  shouldLatchSshClientFailure
} from './backend-start-failure'
import {
  collectSshConfigHosts,
  effectiveSshConfigFingerprint,
  parseSshConfigHosts,
  parseSshConfigIncludes,
  parseSshGOutput
} from './ssh-config'

vi.mock('./backend-claim', () => ({ execText: vi.fn() }))

test('ssh -G timeouts stay retryable and the next probe can succeed', async () => {
  for (const cause of [
    Object.assign(new Error('Command failed: ssh -G -- box'), { killed: true, signal: 'SIGTERM', code: null }),
    Object.assign(new Error('Command failed: ssh -G -- box'), { killed: true }),
    Object.assign(new Error('Command failed: ssh -G -- box'), { signal: 'SIGTERM' }),
    Object.assign(new Error('Command failed: ssh -G -- box'), { code: 'ETIMEDOUT' }),
    new Error('ssh timed out after 10000ms')
  ]) {
    vi.mocked(execText).mockRejectedValueOnce(cause)
    await assert.rejects(effectiveSshConfigFingerprint({ host: 'box' }, 'ssh'), error => {
      assert.ok(error instanceof Error)

      const context = {
        attemptedRemote: true,
        isReauth: false,
        isSshClientFailed: isSshClientFailedBootFailure(error)
      }

      assert.equal(context.isSshClientFailed, false)
      assert.equal(shouldLatchSshClientFailure(context), false)
      assert.equal(isRetryableRemoteBootFailure(context), true)

      return true
    })
    vi.mocked(execText).mockResolvedValueOnce('hostname box')
    assert.match(await effectiveSshConfigFingerprint({ host: 'box' }, 'ssh'), /^[a-f0-9]{64}$/)
  }
})

test('ssh -G missing/inaccessible clients and invalid config still latch', async () => {
  for (const cause of [
    Object.assign(new Error('spawn ssh ENOENT'), { code: 'ENOENT' }),
    Object.assign(new Error('spawn ssh EACCES'), { code: 'EACCES' }),
    Object.assign(new Error('Bad configuration option: invalid'), { code: 255, killed: false, signal: null })
  ]) {
    vi.mocked(execText).mockRejectedValueOnce(cause)
    await assert.rejects(effectiveSshConfigFingerprint({ host: 'box' }, 'ssh'), error => {
      const context = {
        attemptedRemote: true,
        isReauth: false,
        isSshClientFailed: isSshClientFailedBootFailure(error)
      }

      assert.equal(context.isSshClientFailed, true)
      assert.equal(shouldLatchSshClientFailure(context), true)
      assert.equal(isRetryableRemoteBootFailure(context), false)

      return true
    })
  }
})

test('parseSshConfigHosts keeps literal aliases and drops wildcard/negated patterns', () => {
  const cfg = [
    'Host devbox',
    '  HostName 10.0.0.5',
    'Host *.internal prod !staging glob*',
    'Host alpha beta',
    '# Host commented-out',
    'host lower-case'
  ].join('\n')

  assert.deepEqual(parseSshConfigHosts(cfg), ['devbox', 'prod', 'alpha', 'beta', 'lower-case'])
})

test('parseSshConfigHosts de-duplicates', () => {
  assert.deepEqual(parseSshConfigHosts('Host box\nHost box\nHost box other'), ['box', 'other'])
})

test('parseSshConfigIncludes extracts include tokens', () => {
  const cfg = 'Include ~/.ssh/config.d/*\nInclude work_hosts personal_hosts\n# Include ignored'
  assert.deepEqual(parseSshConfigIncludes(cfg), ['~/.ssh/config.d/*', 'work_hosts', 'personal_hosts'])
})

test('collectSshConfigHosts follows Include directives (read-only)', () => {
  const files = {
    '/home/u/.ssh/config': 'Host main\nInclude work\nInclude ~/abs_inc',
    '/home/u/.ssh/work': 'Host work-box\nInclude nested',
    '/home/u/.ssh/nested': 'Host deep',
    '/home/u/abs_inc': 'Host home-abs'
  }

  const hosts = collectSshConfigHosts('/home/u/.ssh/config', {
    homeDir: '/home/u',
    readFile: p => files[p.replaceAll(path.sep, '/')] ?? null
  })

  assert.deepEqual(hosts.sort(), ['deep', 'home-abs', 'main', 'work-box'].sort())
})

test('collectSshConfigHosts tolerates a missing config file', () => {
  assert.deepEqual(collectSshConfigHosts('/nope/config', { homeDir: '/home/u', readFile: () => null }), [])
})

test('collectSshConfigHosts does not loop on a self-include cycle', () => {
  const files = {
    '/home/u/.ssh/config': 'Host a\nInclude loop',
    '/home/u/.ssh/loop': 'Host b\nInclude config' // points back at config
  }

  const hosts = collectSshConfigHosts('/home/u/.ssh/config', {
    homeDir: '/home/u',
    readFile: p => files[p.replaceAll(path.sep, '/')] ?? null
  })

  assert.deepEqual(hosts.sort(), ['a', 'b'])
})

test('collectSshConfigHosts expands globbed includes via injected globSync', () => {
  const files = {
    '/home/u/.ssh/config': 'Host root\nInclude config.d/*',
    '/home/u/.ssh/config.d/10-work': 'Host work',
    '/home/u/.ssh/config.d/20-home': 'Host home'
  }

  const hosts = collectSshConfigHosts('/home/u/.ssh/config', {
    homeDir: '/home/u',
    readFile: p => files[p.replaceAll(path.sep, '/')] ?? null,
    globSync: pattern =>
      pattern.replaceAll(path.sep, '/').endsWith('config.d/*')
        ? ['/home/u/.ssh/config.d/10-work', '/home/u/.ssh/config.d/20-home']
        : [pattern]
  })

  assert.deepEqual(hosts.sort(), ['home', 'root', 'work'].sort())
})

test('parseSshGOutput pulls hostname/user/port/identityfile', () => {
  const out = [
    'host devbox',
    'hostname 10.0.0.5',
    'user alice',
    'port 2222',
    'identityfile ~/.ssh/id_ed25519',
    'forwardagent no'
  ].join('\n')

  assert.deepEqual(parseSshGOutput(out), {
    hostname: '10.0.0.5',
    user: 'alice',
    port: 2222,
    identityFile: '~/.ssh/id_ed25519'
  })
})

test('parseSshGOutput takes the FIRST identityfile and tolerates missing keys', () => {
  const out = 'hostname box\nidentityfile ~/.ssh/a\nidentityfile ~/.ssh/b'
  const parsed = parseSshGOutput(out)
  assert.equal(parsed.identityFile, '~/.ssh/a')
  assert.equal(parsed.user, null)
  assert.equal(parsed.port, null)
})
