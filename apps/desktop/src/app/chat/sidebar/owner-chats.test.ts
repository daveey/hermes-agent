import { describe, expect, it } from 'vitest'

import type { SessionInfo } from '@/hermes'

import { isKanbanOwnerSession, ownerChatPolicy, sessionHasOpenCards } from './owner-chats'

function makeSession(id: string, extra: Record<string, unknown> = {}): SessionInfo {
  return {
    id,
    last_active: 100,
    message_count: 1,
    source: 'desktop',
    started_at: 100,
    title: id,
    ...extra
  } as unknown as SessionInfo
}

describe('ownerChatPolicy', () => {
  it('identifies kanban_owner_* sessions by id or lineage root', () => {
    expect(isKanbanOwnerSession(makeSession('kanban_owner_terminal'))).toBe(true)
    expect(isKanbanOwnerSession(makeSession('s1', { _lineage_root_id: 'kanban_owner_root' }))).toBe(true)
    expect(isKanbanOwnerSession(makeSession('local-abc123'))).toBe(false)
    expect(isKanbanOwnerSession(makeSession('needs_you_inbox'))).toBe(false)
  })

  it('partitions kanban owners out of pinned and keeps only active owners in background', () => {
    const userPin = makeSession('local-user-1', { last_active: 50 })
    const idleOwner = makeSession('kanban_owner_idle', { last_active: 300 })
    const activeOwnerOld = makeSession('kanban_owner_active_old', { kanban_active: 1, last_active: 100 })
    const blockedOwnerNew = makeSession('kanban_owner_blocked_new', { kanban_blocked: 2, last_active: 200 })

    const { background, pinned } = ownerChatPolicy.partition([userPin, idleOwner, activeOwnerOld, blockedOwnerNew])

    expect(pinned.map(s => s.id)).toEqual(['local-user-1'])
    expect(background.map(s => s.id)).toEqual(['kanban_owner_blocked_new', 'kanban_owner_active_old'])
  })

  it('detects open cards across kanban count fields and needs_you', () => {
    expect(sessionHasOpenCards(makeSession('kanban_owner_idle'))).toBe(false)
    expect(sessionHasOpenCards(makeSession('kanban_owner_a', { kanban_active: 1 }))).toBe(true)
    expect(sessionHasOpenCards(makeSession('kanban_owner_b', { kanban_blocked: 1 }))).toBe(true)
    expect(sessionHasOpenCards(makeSession('kanban_owner_h', { kanban_held: 1 }))).toBe(true)
    expect(sessionHasOpenCards(makeSession('kanban_owner_p', { kanban_parked: 1 }))).toBe(true)
    expect(sessionHasOpenCards(makeSession('kanban_owner_s', { kanban_stalled: 1 }))).toBe(true)
    expect(sessionHasOpenCards(makeSession('kanban_owner_n', { needs_you: [{ id: 'x' }] }))).toBe(true)
  })

  it('excludes kanban_owner_* sessions from ordinary lists and projects even if unpinned', () => {
    const idleOwner = makeSession('kanban_owner_idle')
    const normal = makeSession('local-1')

    expect(ownerChatPolicy.outsideOrdinaryLists(idleOwner, () => false)).toBe(true)
    expect(ownerChatPolicy.outsideOrdinaryLists(normal, () => false)).toBe(false)
    expect(ownerChatPolicy.hiddenFromProjects(idleOwner, () => false, false, () => true)).toBe(true)
    expect(ownerChatPolicy.hiddenFromProjects(normal, () => false, false, () => true)).toBe(false)
    expect(ownerChatPolicy.hiddenFromProjects(normal, () => false, true, () => false)).toBe(true)
  })
})
