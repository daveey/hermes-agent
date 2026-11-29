import { describe, expect, it } from 'vitest'

import type { SessionInfo } from '@/types/hermes'

import { buildSessionByAnyId, resolvePinnedSessions, sessionPinIndex } from './session-index'

const row = (id: string, extra: Partial<SessionInfo> = {}): SessionInfo =>
  ({ id, message_count: 1, source: 'cli', started_at: 0, title: id, ...extra }) as SessionInfo

// No pin write in flight — the server flag is trustworthy.
const settled: ReadonlySet<string> = new Set()

describe('buildSessionByAnyId', () => {
  it('does not hide unresolved stored pins from project rows', () => {
    // The project renderer may carry a row absent from every indexed slice.
    const projectRow = row('missing')
    const pins = resolvePinnedSessions(['missing'], new Map(), [], settled)
    const hidden = sessionPinIndex.identities(pins)
    expect([projectRow].filter(session => !hidden.has(session.id))).toEqual([projectRow])
    expect(hidden.has('missing')).toBe(false)
  })

  it('indexes tree previews and nested lanes below fresh recents', () => {
    const old = row('old-tip', { _lineage_root_id: 'old-root' })
    const recent = row('same', { title: 'fresh', _lineage_root_id: 'shared-root' })

    const tree = [
      {
        id: 'p',
        label: 'P',
        path: null,
        sessionCount: 3,
        previewSessions: [row('preview'), row('same', { title: 'stale', _lineage_root_id: 'shared-root' })],
        repos: [
          {
            id: 'r',
            label: 'R',
            path: null,
            sessionCount: 1,
            groups: [{ id: 'g', label: 'G', path: null, sessions: [old] }]
          }
        ]
      }
    ]

    const index = buildSessionByAnyId([recent], [], [], tree)
    expect(index.get('same')).toBe(recent)
    expect(index.get('shared-root')).toBe(recent)
    expect(index.get('preview')?.id).toBe('preview')
    const pins = resolvePinnedSessions(['old-root'], index, [], settled)
    expect(pins).toEqual([old])
    expect([...sessionPinIndex.identities(pins)]).toEqual(['old-tip', 'old-root'])
  })

  it('limits tree fallback to the active profile scope and shared visibility predicate', () => {
    const visible = row('visible', { profile: 'default' })
    const excluded = row('excluded', { profile: 'default' })
    const foreign = row('foreign', { profile: 'other' })

    const tree = [
      { id: 'p', label: 'P', path: null, sessionCount: 3, repos: [], previewSessions: [visible, excluded, foreign] }
    ]

    const matches = (session: SessionInfo) => session.id !== 'excluded'
    const scoped = buildSessionByAnyId([], [], [], tree, { profileScope: 'default', matches })
    expect(resolvePinnedSessions(['visible', 'excluded', 'foreign'], scoped, [], settled)).toEqual([visible])
    const all = buildSessionByAnyId([], [], [], tree, { profileScope: '__all__', matches })
    expect(resolvePinnedSessions(['visible', 'excluded', 'foreign'], all, [], settled)).toEqual([visible, foreign])
  })

  it('resolves a pin from every slice the sidebar fetches', () => {
    // The contract that matters: a pin is looked up in this map no matter
    // which slice owns the row. Messaging is the one that regressed — a
    // pinned session is filtered out of its own section, so a miss here
    // removes it from the sidebar entirely rather than just misplacing it.
    const index = buildSessionByAnyId([row('recent')], [row('cron_job_1')], [row('telegram_42')])

    for (const id of ['recent', 'cron_job_1', 'telegram_42']) {
      expect(index.get(id)?.id).toBe(id)
    }
  })

  it('resolves a pin stored on the pre-compression lineage root', () => {
    const index = buildSessionByAnyId([], [], [row('tip', { _lineage_root_id: 'root' })])

    // Both identities point at the one live row.
    expect(index.get('root')?.id).toBe('tip')
    expect(index.get('tip')?.id).toBe('tip')
  })

  it('lets a recents row win a direct id collision', () => {
    const index = buildSessionByAnyId(
      [row('dupe', { title: 'from recents' })],
      [],
      [row('dupe', { title: 'from messaging' })]
    )

    expect(index.get('dupe')?.title).toBe('from recents')
  })

  it('does not let a lineage alias clobber a real row under that id', () => {
    // 'root' is a live session in its own right AND another row's lineage
    // root; the real row must win so the pin opens the right conversation.
    const index = buildSessionByAnyId([row('root')], [], [row('tip', { _lineage_root_id: 'root' })])

    expect(index.get('root')?.id).toBe('root')
  })
})

describe('resolvePinnedSessions', () => {
  it('resolves local pin ids in their hand-picked order', () => {
    const sessions = [row('a'), row('b'), row('c')]
    const index = buildSessionByAnyId(sessions, [], [])

    expect(resolvePinnedSessions(['c', 'a'], index, sessions, settled).map(s => s.id)).toEqual(['c', 'a'])
  })

  it('falls back to the server pinned flag when localStorage is cold (#85969)', () => {
    // Backend says pinned=1 but the local pin set is empty (cold localStorage
    // after a reload, pin from another client, clobbered persist). Every other
    // list filters the row out as pinned, so if the Pinned section can't
    // resolve it the session vanishes from the sidebar entirely.
    const sessions = [row('a', { pinned: true }), row('b', { pinned: false })]
    const index = buildSessionByAnyId(sessions, [], [])

    expect(resolvePinnedSessions([], index, sessions, settled).map(s => s.id)).toEqual(['a'])
  })

  it('does not duplicate a session held both locally and server-side', () => {
    const sessions = [row('a', { pinned: true })]
    const index = buildSessionByAnyId(sessions, [], [])

    expect(resolvePinnedSessions(['a'], index, sessions, settled).map(s => s.id)).toEqual(['a'])
  })

  it('does not duplicate a server-pinned row whose pin is stored on the lineage root', () => {
    const sessions = [row('tip', { _lineage_root_id: 'root', pinned: true })]
    const index = buildSessionByAnyId(sessions, [], [])

    expect(resolvePinnedSessions(['root'], index, sessions, settled).map(s => s.id)).toEqual(['tip'])
  })

  it('keeps locally pinned rows ahead of server-only fallback pins', () => {
    const sessions = [row('server-pin', { pinned: true }), row('local-pin')]
    const index = buildSessionByAnyId(sessions, [], [])

    expect(resolvePinnedSessions(['local-pin'], index, sessions, settled).map(s => s.id)).toEqual([
      'local-pin',
      'server-pin'
    ])
  })

  it('does not resurrect a session the user just unpinned', () => {
    // The unpin left the local set immediately, but the loaded row still says
    // pinned=true until a page issued after the PATCH lands. Reading that as a
    // foreign pin parked the session at the bottom of Pinned for a whole
    // refresh cycle before it moved to Sessions.
    const sessions = [row('just-unpinned', { pinned: true })]
    const index = buildSessionByAnyId(sessions, [], [])

    expect(resolvePinnedSessions([], index, sessions, new Set(['just-unpinned']))).toEqual([])
  })

  it('fences a stale row under the lineage root the pin was written on', () => {
    const sessions = [row('tip', { _lineage_root_id: 'root', pinned: true })]
    const index = buildSessionByAnyId(sessions, [], [])

    expect(resolvePinnedSessions([], index, sessions, new Set(['root']))).toEqual([])
  })

  it('still adopts a foreign pin while an unrelated write is in flight', () => {
    // The fence is per id, not a blanket "trust nothing" switch.
    const sessions = [row('foreign', { pinned: true })]
    const index = buildSessionByAnyId(sessions, [], [])

    expect(resolvePinnedSessions([], index, sessions, new Set(['other'])).map(s => s.id)).toEqual(['foreign'])
  })

  it('does not reshuffle Show-all pins that already live in the local set', () => {
    // Foreign-profile rows used to miss the per-profile local copy and fall
    // through the recency-ordered fallback, so a click (last_active bump)
    // reshuffled the whole Pinned section. A connection-wide local set keeps
    // the hand-picked order even when recency changes.
    const sessions = [
      row('foreign', { last_active: 1, pinned: true, profile: 'k9' }),
      row('local', { last_active: 50, pinned: true, profile: 'default' })
    ]

    const index = buildSessionByAnyId(sessions, [], [])

    expect(resolvePinnedSessions(['foreign', 'local'], index, sessions, settled).map(s => s.id)).toEqual([
      'foreign',
      'local'
    ])

    const clicked = [
      row('foreign', { last_active: 99, pinned: true, profile: 'k9' }),
      row('local', { last_active: 50, pinned: true, profile: 'default' })
    ]

    expect(resolvePinnedSessions(['foreign', 'local'], index, clicked, settled).map(s => s.id)).toEqual([
      'foreign',
      'local'
    ])
  })

  it('ignores rows from a backend that predates the pinned flag', () => {
    // `pinned` undefined means "no opinion", never "pinned".
    const sessions = [row('a')]
    const index = buildSessionByAnyId(sessions, [], [])

    expect(resolvePinnedSessions([], index, sessions, settled)).toEqual([])
  })
})

describe('owner-qualified pins', () => {
  const owned = (gateway: string, extra: Partial<SessionInfo> = {}) =>
    row('kanban_owner_terminal', {
      connection_id: gateway,
      outcome: {
        kind: 'done',
        status: { identity: { gateway, owner_epoch: 'e', profile: 'default', session_id: 'kanban_owner_terminal' } }
      },
      ...extra
    } as Partial<SessionInfo>)

  it('shows both server-pinned twins from different gateways and still dedupes the same owner', () => {
    const a = owned('gw-a', { pinned: true })
    const b = owned('gw-b', { pinned: true })
    const index = buildSessionByAnyId([a, b], [], [])

    // bare legacy pin resolves the index winner; the other owner's pinned twin comes via the row flag
    expect(resolvePinnedSessions(['kanban_owner_terminal'], index, [a, b], settled)).toHaveLength(2)
    expect(resolvePinnedSessions([], index, [a, owned('gw-a', { pinned: true })], settled)).toHaveLength(1)
  })

  it('resolves an owner-qualified pin exactly, bare pins stay a legacy fallback', () => {
    const a = owned('gw-a')
    const b = owned('gw-b')
    const index = buildSessionByAnyId([a, b], [], [])

    expect(index.get('gw-a\0kanban_owner_terminal')).toBe(a)
    expect(index.get('gw-b\0kanban_owner_terminal')).toBe(b)
    expect(resolvePinnedSessions(['gw-a\0kanban_owner_terminal'], index, [], settled)).toEqual([a])
    expect(resolvePinnedSessions(['kanban_owner_terminal'], index, [], settled)).toHaveLength(1)
  })
})
