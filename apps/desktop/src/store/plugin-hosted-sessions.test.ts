import { afterEach, describe, expect, it } from 'vitest'

import {
  $pluginHostedSessions,
  clearPluginHostedSessions,
  hostedSessionIdentitySets,
  hostedSessionProfile,
  hostedSessionStoredId,
  isPluginHostedSession,
  registerPluginHostedSession
} from './plugin-hosted-sessions'

describe('plugin-hosted-sessions store', () => {
  afterEach(() => {
    clearPluginHostedSessions()
  })

  it('registers normalized ids, supports lookup helpers, and disposes idempotently', () => {
    const dispose = registerPluginHostedSession({
      profile: '  work  ',
      runtimeId: ' rt-hosted-1 ',
      storedSessionId: ' stored-hosted-1 '
    })

    expect($pluginHostedSessions.get()).toHaveLength(1)
    expect(isPluginHostedSession('rt-hosted-1')).toBe(true)
    expect(isPluginHostedSession('stored-hosted-1')).toBe(true)
    expect(isPluginHostedSession('  rt-hosted-1  ')).toBe(true)
    expect(isPluginHostedSession('other')).toBe(false)
    expect(isPluginHostedSession('')).toBe(false)
    expect(isPluginHostedSession(null)).toBe(false)
    expect(isPluginHostedSession(undefined)).toBe(false)

    expect(hostedSessionStoredId('rt-hosted-1')).toBe('stored-hosted-1')
    expect(hostedSessionStoredId('stored-hosted-1')).toBe('stored-hosted-1')
    expect(hostedSessionStoredId('other')).toBeUndefined()

    expect(hostedSessionProfile('rt-hosted-1')).toBe('work')
    expect(hostedSessionProfile('stored-hosted-1')).toBe('work')
    expect(hostedSessionProfile('other')).toBeUndefined()

    const sets = hostedSessionIdentitySets($pluginHostedSessions.get())

    expect([...sets.runtimeIds]).toEqual(['rt-hosted-1'])
    expect([...sets.storedIds]).toEqual(['stored-hosted-1'])

    dispose()
    expect($pluginHostedSessions.get()).toHaveLength(0)
    expect(isPluginHostedSession('rt-hosted-1')).toBe(false)
    expect(hostedSessionStoredId('rt-hosted-1')).toBeUndefined()
    expect(hostedSessionProfile('rt-hosted-1')).toBeUndefined()

    // Idempotent second dispose does not throw or disturb later entries.
    const disposeOther = registerPluginHostedSession({ runtimeId: 'rt-other' })

    dispose()
    expect($pluginHostedSessions.get()).toHaveLength(1)
    expect(isPluginHostedSession('rt-other')).toBe(true)
    disposeOther()
  })

  it('returns a no-op disposer when both runtimeId and storedSessionId are empty', () => {
    const d1 = registerPluginHostedSession({})
    const d2 = registerPluginHostedSession({ profile: 'work', runtimeId: '   ', storedSessionId: '' })
    const d3 = registerPluginHostedSession({ runtimeId: null, storedSessionId: undefined })

    expect($pluginHostedSessions.get()).toHaveLength(0)
    d1()
    d2()
    d3()
    expect($pluginHostedSessions.get()).toHaveLength(0)
  })

  it('removes only its own registration when duplicate identities are registered', () => {
    const disposeFirst = registerPluginHostedSession({
      profile: 'default',
      runtimeId: 'rt-dup',
      storedSessionId: 'stored-dup'
    })

    const disposeSecond = registerPluginHostedSession({
      profile: 'default',
      runtimeId: 'rt-dup',
      storedSessionId: 'stored-dup'
    })

    expect($pluginHostedSessions.get()).toHaveLength(2)

    disposeFirst()
    expect($pluginHostedSessions.get()).toHaveLength(1)
    expect(isPluginHostedSession('rt-dup')).toBe(true)

    disposeSecond()
    expect($pluginHostedSessions.get()).toHaveLength(0)
    expect(isPluginHostedSession('rt-dup')).toBe(false)
  })
})
