import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { expect, test, vi } from 'vitest'

import { PROFILE_ID_ARG_RE } from '../../shared/src/profile-id'

import { createDesktopProfileRuntime } from './desktop-profile-ipc'

test('desktop profile runtime validates routes against connections and notifies on default changes', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'desktop-profile-ipc-'))
  const configPath = path.join(root, 'active-profile.json')
  const hermesHome = path.join(root, 'hermes')
  const changed: unknown[] = []

  try {
    const runtime = createDesktopProfileRuntime({
      configPath,
      hermesHome,
      isHermesProcess: () => false,
      isValidProfileName: name => PROFILE_ID_ARG_RE.test(name),
      onDefaultChanged: route => changed.push(route),
      readConnections: () => [{ id: 'local' }, { id: 'hermes-hub' }],
      writeFileAtomic: (target, content) => fs.writeFileSync(target, content, 'utf8')
    })

    runtime.validateRoute({ connectionId: 'hermes-hub', profile: 'research' })
    assert.throws(() => runtime.validateRoute({ connectionId: 'missing', profile: 'research' }), /No connection/)

    assert.deepEqual(runtime.preferences.setDefault({ connectionId: 'hermes-hub', profile: 'research' }), {
      connectionId: 'hermes-hub',
      profile: 'research'
    })
    assert.deepEqual(changed, [{ connectionId: 'hermes-hub', profile: 'research' }])
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})

test('migrateActiveProfileIfMissing runs once per runtime instance and writes atomically', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'desktop-profile-mig-'))
  const configPath = path.join(root, 'active-profile.json')
  const hermesHome = path.join(root, 'hermes')
  fs.mkdirSync(path.join(hermesHome, 'profiles', 'work'), { recursive: true })
  fs.writeFileSync(path.join(hermesHome, 'active_profile'), 'work\n', 'utf8')
  const writes: Array<{ content: string; target: string }> = []

  try {
    const runtime = createDesktopProfileRuntime({
      configPath,
      hermesHome,
      isHermesProcess: () => false,
      isValidProfileName: name => PROFILE_ID_ARG_RE.test(name),
      readConnections: () => [{ id: 'local' }],
      writeFileAtomic: (target, content) => {
        writes.push({ content, target })
        fs.writeFileSync(target, content, 'utf8')
      }
    })

    assert.equal(runtime.migrateActiveProfileIfMissing(), true)
    assert.equal(runtime.readActive(), 'work')
    assert.equal(writes.length, 1)
    assert.equal(writes[0]?.target, configPath)

    // Second call is latched as a no-op even if the file were removed later.
    fs.rmSync(configPath)
    assert.equal(runtime.migrateActiveProfileIfMissing(), false)
    assert.equal(writes.length, 1)
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})

test('registerIpc wires hermes:profile:get/remember/set and hermes:profile:default:* handlers', async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'desktop-profile-handlers-'))
  const configPath = path.join(root, 'active-profile.json')
  const hermesHome = path.join(root, 'hermes')
  const handlers = new Map<string, (...args: any[]) => unknown>()
  const teardownPrimaryBackendAndWait = vi.fn(async () => undefined)
  const reloadMainWindow = vi.fn()
  const assertCanMutateManagedPrimaryRouting = vi.fn()

  try {
    const runtime = createDesktopProfileRuntime({
      configPath,
      hermesHome,
      isHermesProcess: () => false,
      isValidProfileName: name => PROFILE_ID_ARG_RE.test(name),
      readConnections: () => [{ id: 'local' }, { id: 'hermes-hub' }],
      writeFileAtomic: (target, content) => fs.writeFileSync(target, content, 'utf8')
    })

    runtime.registerIpc(
      {
        handle: (channel, listener) => {
          handlers.set(channel, listener)
        }
      },
      {
        assertCanMutateManagedPrimaryRouting,
        reloadMainWindow,
        teardownPrimaryBackendAndWait
      }
    )

    assert.deepEqual(await handlers.get('hermes:profile:get')!({}), { profile: null })
    assert.deepEqual(await handlers.get('hermes:profile:remember')!({}, 'research'), { profile: 'research' })
    expect(teardownPrimaryBackendAndWait).not.toHaveBeenCalled()
    expect(reloadMainWindow).not.toHaveBeenCalled()

    assert.deepEqual(await handlers.get('hermes:profile:set')!({}, 'work'), { profile: 'work' })
    expect(assertCanMutateManagedPrimaryRouting).toHaveBeenCalledTimes(1)
    expect(teardownPrimaryBackendAndWait).toHaveBeenCalledTimes(1)
    expect(reloadMainWindow).toHaveBeenCalledTimes(1)
    assert.deepEqual(await handlers.get('hermes:profile:get')!({}), { profile: 'work' })

    await handlers.get('hermes:profile:default:set')!({}, { connectionId: 'hermes-hub', profile: 'work' })
    assert.deepEqual(await handlers.get('hermes:profile:default:get')!({}), {
      connectionId: 'hermes-hub',
      profile: 'work'
    })
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})
