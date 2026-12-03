import { afterEach, describe, expect, it } from 'vitest'

import { $sessions } from '@/store/session'
import { makeSessionInfo } from '@/test/session-info'

import { sessionsHost } from './sessions'

describe('sessionsHost.rows', () => {
  afterEach(() => {
    $sessions.set([])
  })

  it('exposes the loaded sidebar rows atom with gateway/profile ownership and subscriptions', () => {
    const seen: number[] = []
    const off = sessionsHost.rows.subscribe(rows => {
      seen.push(rows.length)
    })

    try {
      const row = makeSessionInfo({
        connection_id: 'hermes-hub',
        id: 'sess-1',
        last_active: 1700000000,
        message_count: 2,
        profile: 'default',
        started_at: 1700000000,
        title: 'Warm me'
      })

      $sessions.set([row])

      expect(sessionsHost.rows.get()).toEqual([row])
      expect(seen).toEqual([0, 1])
    } finally {
      off()
    }
  })
})
