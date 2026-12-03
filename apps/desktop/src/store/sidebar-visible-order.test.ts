// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { $sessions } from '@/store/session'
import { $blockedSessionIds, $muteWriteGuard, resetParkRowsForTests } from '@/store/session-blocked'

import { nextSidebarSessionId, sidebarSessionOrder } from './sidebar-visible-order'

function mountRow(id: string, stripe?: string) {
  const el = document.createElement('div')
  el.dataset.sidebarSessionId = id

  if (stripe) {
    el.dataset.sidebarStripe = stripe
  }

  document.body.append(el)
}

describe('sidebar-visible-order (⌘] / ⌘[ / ⌘⇧] / ⌘⇧[)', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    $sessions.set([])
    $blockedSessionIds.set([])
    $muteWriteGuard.set(new Map())
    resetParkRowsForTests()
  })

  afterEach(() => {
    document.body.innerHTML = ''
    $sessions.set([])
    $blockedSessionIds.set([])
    $muteWriteGuard.set(new Map())
    resetParkRowsForTests()
  })

  it('reads deduped DOM order and steps only to green/red stripes, wrapping around', () => {
    mountRow('a', 'done')
    mountRow('b')
    mountRow('c', 'waiting')
    mountRow('d', 'stuck')
    mountRow('e', 'attention')

    expect(sidebarSessionOrder()).toEqual(['a', 'b', 'c', 'd', 'e'])
    expect(nextSidebarSessionId('a', 1, false)).toBe('d')
    expect(nextSidebarSessionId('d', 1, false)).toBe('e')
    expect(nextSidebarSessionId('e', 1, false)).toBe('a')
    expect(nextSidebarSessionId('a', -1, false)).toBe('e')
  })

  it('skips blocked (⌘B) sessions for both needs-you and Shift any-session stepping', () => {
    mountRow('a', 'done')
    mountRow('b', 'stuck')
    mountRow('c')
    mountRow('d', 'done')

    $blockedSessionIds.set(['b'])

    expect(nextSidebarSessionId('a', 1, false)).toBe('d')
    expect(nextSidebarSessionId('a', 1, true)).toBe('c')
    expect(nextSidebarSessionId('c', -1, true)).toBe('a')
  })

  it('returns null when no other session has a stripe unless fallbackToAny is set', () => {
    mountRow('a', 'done')
    mountRow('b')
    mountRow('c', 'waiting')

    expect(nextSidebarSessionId('a', 1, false)).toBeNull()
    expect(nextSidebarSessionId('a', 1, false, true)).toBe('b')
    expect(nextSidebarSessionId('a', 1, true)).toBe('b')
  })
})
