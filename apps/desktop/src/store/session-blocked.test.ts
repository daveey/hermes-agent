// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { resolveSessionStripe } from '@/app/chat/sidebar/session-row-stripe'
import type * as HermesApi from '@/hermes'
import type * as Notifications from '@/store/notifications'
import { $sessions } from '@/store/session'
import { makeSessionInfo } from '@/test/session-info'

import {
  $blockedSessionIds,
  $muteWriteGuard,
  isSessionParked,
  resetParkRowsForTests,
  toggleSessionBlocked,
  writeSessionMuted
} from './session-blocked'

const mocks = vi.hoisted(() => ({
  notifyError: vi.fn(),
  setSessionMutedRemote: vi.fn()
}))

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<typeof HermesApi>()),
  setSessionMutedRemote: mocks.setSessionMutedRemote
}))

vi.mock('@/store/notifications', async importOriginal => ({
  ...(await importOriginal<typeof Notifications>()),
  notifyError: mocks.notifyError
}))

const doneOutcome = (id: string) => ({
  kind: 'done' as const,
  status: {
    coverage: { reasons: [], state: 'complete' as const },
    generation: 1,
    identity: { gateway: 'hub', owner_epoch: 'e1', profile: 'default', session_id: id },
    kind: 'done' as const,
    presentation: { reason_codes: [], stripe: 'done' as const },
    revision: 1,
    status_version: 1 as const
  }
})

describe('session-blocked (⌘B)', () => {
  beforeEach(() => {
    $blockedSessionIds.set([])
    $muteWriteGuard.set(new Map())
    $sessions.set([])
    resetParkRowsForTests()
    mocks.setSessionMutedRemote.mockReset().mockResolvedValue({ muted: true, ok: true })
    mocks.notifyError.mockReset()
  })

  afterEach(() => {
    $blockedSessionIds.set([])
    $muteWriteGuard.set(new Map())
    $sessions.set([])
    resetParkRowsForTests()
  })

  it('optimistically parks a session, posts mute, and resolves a blocked stripe', async () => {
    const row = makeSessionInfo({ id: 's1', muted: false, outcome: doneOutcome('s1'), profile: 'default' })
    $sessions.set([row])

    expect(resolveSessionStripe(row, true).statusStripe).toBe('done')
    expect(toggleSessionBlocked('s1')).toBe(true)
    expect(isSessionParked('s1', row)).toBe(true)
    expect(resolveSessionStripe(row, true).statusStripe).toBe('blocked')

    await Promise.resolve()
    expect(mocks.setSessionMutedRemote).toHaveBeenCalledWith(row, true)
  })

  it('restores prior stripe immediately on unpark even while canonical outcome still says muted', async () => {
    const row = makeSessionInfo({ id: 's1', muted: false, outcome: doneOutcome('s1'), profile: 'default' })
    $sessions.set([row])

    await writeSessionMuted(row, true, mocks.setSessionMutedRemote)

    const mutedRow = {
      ...row,
      muted: true,
      outcome: {
        ...doneOutcome('s1'),
        kind: 'muted' as const,
        status: {
          ...doneOutcome('s1').status,
          kind: 'muted' as const,
          presentation: { reason_codes: [], stripe: 'blocked' as const }
        }
      }
    }

    await writeSessionMuted(mutedRow, false, mocks.setSessionMutedRemote)

    expect(isSessionParked('s1', mutedRow)).toBe(false)
    expect(resolveSessionStripe(mutedRow, true).statusStripe).toBe('done')
  })

  it('rolls back local state and notifies when remote mute fails with a non-404 error', async () => {
    const row = makeSessionInfo({ id: 's1', muted: false })
    $sessions.set([row])
    mocks.setSessionMutedRemote.mockRejectedValueOnce(new Error('network'))

    await writeSessionMuted(row, true, mocks.setSessionMutedRemote)

    expect(isSessionParked('s1', row)).toBe(false)
    expect(mocks.notifyError).toHaveBeenCalledOnce()
  })

  it('keeps local park on 404 (older backend without /mute endpoint)', async () => {
    const row = makeSessionInfo({ id: 's1' })
    $sessions.set([row])
    mocks.setSessionMutedRemote.mockRejectedValueOnce(new Error('404 Not Found'))

    await writeSessionMuted(row, true, mocks.setSessionMutedRemote)

    expect(isSessionParked('s1', row)).toBe(true)
    expect(mocks.notifyError).not.toHaveBeenCalled()
  })

  it('ignores stale resolution and rolls back row.muted cleanly on rapid double toggle', async () => {
    const row = makeSessionInfo({ id: 's1', muted: false })
    $sessions.set([row])

    let resolveFirst!: (value: unknown) => void
    let rejectSecond!: (err: Error) => void
    const firstPost = new Promise(r => {
      resolveFirst = r
    })
    const secondPost = new Promise((_r, rej) => {
      rejectSecond = rej
    })

    const p1 = writeSessionMuted(row, true, () => firstPost)

    expect($sessions.get()[0]?.muted).toBe(true)

    const rowAfterFirst = $sessions.get()[0]!
    const p2 = writeSessionMuted(rowAfterFirst, false, () => secondPost)

    expect($sessions.get()[0]?.muted).toBe(false)

    // First write resolves out of order after the second started: must not overwrite row.muted back to true prematurely.
    resolveFirst({ muted: true, ok: true })
    await p1

    expect($sessions.get()[0]?.muted).toBe(false)

    // Second write fails: rolls back row.muted and local blocked state to true (pre-second state).
    rejectSecond(new Error('network'))
    await p2

    expect($sessions.get()[0]?.muted).toBe(true)
    expect(isSessionParked('s1', $sessions.get()[0])).toBe(true)
  })
})
