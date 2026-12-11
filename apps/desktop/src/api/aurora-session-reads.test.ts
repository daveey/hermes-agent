import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { $transcriptTailBySessionId, transcriptTailState } from '@/store/transcript-tail'

import { setApiRequestConnection, setApiRequestProfile } from './client'
import {
  getSession,
  getLatestSessionMessages,
  getOlderSessionMessages,
  listAllProfileSessions,
  listSidebarSessions
} from './sessions'

const api = vi.fn()
const row = (id = 's', profile_name = 'work') => ({
  id,
  profile_name,
  started_at: '2026-01-01T00:00:00Z',
  ended_at: null,
  last_activity_at: '2026-01-02T00:00:00Z',
  last_read_at: '2026-01-01T00:00:00Z',
  message_count: 3,
  metadata: { connection_id: 'owner', preview: 'hello' }
})
const message = (id: number) => ({
  id,
  role: 'assistant',
  content: 'reply',
  created_at: '2026-01-02T00:00:00Z',
  metadata: { display_content: 'visible', display_kind: 'assistant', turn_id: 'turn' }
})

beforeEach(() => {
  api.mockReset()
  Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { api } })
  setApiRequestConnection('owner')
  setApiRequestProfile('work')
  $transcriptTailBySessionId.set({})
})
afterEach(() => {
  setApiRequestConnection(null)
  setApiRequestProfile(null)
  Reflect.deleteProperty(window, 'hermesDesktop')
})

it('keeps list filters, CP totals, pins and explicit owner metadata on direct reads', async () => {
  api.mockResolvedValue({ sessions: [row(), { ...row('pin'), pinned: true }], total: 17, profile_totals: { work: 17 } })
  const result = await listAllProfileSessions(
    1,
    1,
    'only',
    'recent',
    'work',
    { sources: ['desktop'], excludeSources: ['cron'] },
    2
  )
  const request = api.mock.calls[0][0]
  const url = new URL(request.path, 'http://test')
  expect(request).toMatchObject({ connectionId: 'owner', profile: 'work' })
  expect(url.pathname).toBe('/api/aurora/sessions')
  expect(Object.fromEntries(url.searchParams)).toMatchObject({
    profile: 'work',
    profile_name: 'work',
    min_messages: '1',
    sources: 'desktop',
    exclude_sources: 'cron',
    archived: 'only',
    order: 'last_activity',
    offset: '2',
    limit: '1'
  })
  expect(result).toMatchObject({ total: 17, profile_totals: { work: 17 }, offset: 2 })
  expect(result.sessions).toHaveLength(2)
  expect(result.sessions[0]).toMatchObject({ profile: 'work', unread: true, preview: 'hello', connection_id: 'owner' })
  expect(Number.isFinite(result.sessions[0].started_at)).toBe(true)
})

it('unwraps the CP detail envelope rather than interpreting it as a session', async () => {
  api.mockResolvedValue({ session: row(), lineage_ids: ['ancestor', 's'] })
  expect(await getSession('s', { connectionId: 'owner', profile: 'work' })).toMatchObject({ id: 's', profile: 'work' })
  expect(api.mock.calls[0][0].path).toBe('/api/aurora/sessions/s?profile=work&profile_name=work')
})

it('hydrates the DISPLAY tail and older page with the same passive owner route', async () => {
  api.mockResolvedValue({
    view: 'display',
    session_found: true,
    session_id: 's',
    messages: Array.from({ length: 120 }, (_, i) => message(i + 1))
  })
  const scope = { connectionId: 'owner', profile: 'work' }
  const tail = await getLatestSessionMessages('s', scope, { passive: true })
  expect(tail.messages[0]).toMatchObject({ display_content: 'visible', turn_id: 'turn', timestamp: 1767312000 })
  expect(tail.pagination).toEqual({ limit: 120, offset: 0, returned: 120, order: 'latest' })
  expect(transcriptTailState('s', scope)).toMatchObject({ nextOffset: 120, possiblyTruncated: true })
  expect(api.mock.calls[0][0]).toMatchObject({ ...scope, passive: true })
  api.mockResolvedValue({ view: 'display', session_found: true, session_id: 's', messages: [message(0)] })
  const older = await getOlderSessionMessages('s', scope, 120)
  expect(older.pagination).toMatchObject({ offset: 120, returned: 1, order: 'latest' })
  expect(
    api.mock.calls.every(
      ([r]) => r.path.startsWith('/api/aurora/sessions/s/messages?') && !r.path.includes('include_compacted')
    )
  ).toBe(true)
})

it.each([{ messages: [] }, { view: 'display', session_found: false, messages: [] }])(
  'refuses missing DISPLAY/session evidence without a legacy retry',
  async response => {
    api.mockResolvedValue(response)
    await expect(getLatestSessionMessages('s', 'work')).rejects.toThrow()
    expect(api).toHaveBeenCalledTimes(1)
    expect($transcriptTailBySessionId.get()).toEqual({})
  }
)

it('fans all-profile discovery into profile-scoped CP reads and never requests a gateway session list', async () => {
  api.mockImplementation(async request =>
    request.path === '/api/profiles'
      ? { profiles: [{ name: 'work' }, { name: 'other' }] }
      : { sessions: [row('s', request.profile)], total: 7, profile_totals: { [request.profile]: 7 } }
  )
  const page = await listAllProfileSessions(2, 1)
  expect(page.total).toBe(14)
  expect(page.profile_totals).toEqual({ work: 7, other: 7 })
  expect(new Set(page.sessions.map(s => s.profile))).toEqual(new Set(['work', 'other']))
  expect(api.mock.calls.every(([r]) => r.path === '/api/profiles' || r.path.startsWith('/api/aurora/sessions?'))).toBe(
    true
  )
  expect(api.mock.calls.every(([r]) => r.connectionId === 'owner')).toBe(true)
})

it('uses only direct source-filtered reads for the migrated sidebar and surfaces upstream errors', async () => {
  api.mockResolvedValue({ sessions: [], total: 0 })
  const request = {
    recentsProfile: 'work',
    recentsLimit: 2,
    recentsExclude: ['cron'],
    cronLimit: 1,
    messagingLimit: 2,
    messagingExclude: ['desktop']
  }
  await listSidebarSessions(request, true)
  expect(api).toHaveBeenCalledTimes(3)
  expect(api.mock.calls.every(([r]) => r.path.startsWith('/api/aurora/sessions?'))).toBe(true)
  api.mockClear().mockRejectedValue(new Error('Aurora unavailable'))
  await expect(listSidebarSessions(request, true)).rejects.toThrow('Aurora unavailable')
  expect(api.mock.calls.every(([r]) => r.path.startsWith('/api/aurora/sessions?'))).toBe(true)
})
