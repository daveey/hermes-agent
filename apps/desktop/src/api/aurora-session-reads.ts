import type { HermesApiRequest } from '@/global'
import type { PaginatedSessions, SessionInfo, SessionMessage } from '@/types/hermes'

import { connectionScoped, hermesApi } from './client'
import { getProfiles } from './profiles'

interface AuroraSession extends Omit<SessionInfo, 'started_at' | 'ended_at'> {
  profile_name: string
  started_at: string | null
  ended_at: string | null
  last_activity_at: string | null
  last_read_at: string | null
  metadata?: Partial<SessionInfo>
}

interface AuroraMessage extends SessionMessage {
  created_at: string | null
  metadata?: Partial<SessionMessage>
}

const seconds = (value: string | null): number => (value ? Date.parse(value) / 1000 : 0)

function session(row: AuroraSession): SessionInfo {
  return {
    ...row.metadata,
    ...row,
    profile: row.profile_name,
    started_at: seconds(row.started_at),
    ended_at: row.ended_at ? seconds(row.ended_at) : null,
    last_active: seconds(row.last_activity_at) || seconds(row.started_at),
    unread: seconds(row.last_activity_at) > seconds(row.last_read_at)
  }
}

/** Only the authenticated DISPLAY proxy may provide history. No gateway/store fallback. */
export async function auroraSessionRead<T>(request: HermesApiRequest): Promise<T> {
  const url = new URL(request.path, 'http://desktop.local')
  const scope = { connectionId: undefined, ...connectionScoped(), ...request }
  const profile = url.searchParams.get('profile') || request.profile
  if (profile === 'all') {
    // Native grants authorize one profile per request. Discovery is read-only;
    // never widen a ticket to 'all' or use the gateway's session aggregator.
    const { profiles } = await getProfiles({ connectionId: scope.connectionId, profile: request.profile })
    const pages = await Promise.all(
      profiles.map(({ name }) => {
        const path = new URL(request.path, url)
        path.searchParams.set('profile', name)
        return auroraSessionRead<PaginatedSessions>({ ...scope, profile: name, path: path.pathname + path.search })
      })
    )
    return {
      limit: Number(url.searchParams.get('limit') || 40),
      offset: Number(url.searchParams.get('offset') || 0),
      total: pages.reduce((total, page) => total + page.total, 0),
      profile_totals: Object.assign({}, ...pages.map(page => page.profile_totals)),
      sessions: pages
        .flatMap(page => page.sessions)
        .sort((a, b) =>
          url.searchParams.get('order') === 'created' ? b.started_at - a.started_at : b.last_active - a.last_active
        )
    } as T
  }
  url.searchParams.delete('include_compacted') // DISPLAY includes compaction-retained rows by definition.
  if (profile) {
    url.searchParams.set('profile', profile)
    url.searchParams.set('profile_name', profile)
  }
  if (url.searchParams.get('order') === 'recent') url.searchParams.set('order', 'last_activity')
  const path = url.pathname.replace(/^\/api\/(?:profiles\/)?sessions/, '/api/aurora/sessions')
  const result = await hermesApi<any>({ ...scope, path: `${path}?${url.searchParams}` })
  if (path.endsWith('/messages')) {
    if (result.view !== 'display') throw new Error('Aurora DISPLAY projection unavailable')
    if (result.session_found === false) throw Object.assign(new Error('Session not found'), { statusCode: 404 })
    const messages = (result.messages as AuroraMessage[]).map(row => ({
      ...row.metadata,
      ...row,
      timestamp: seconds(row.created_at)
    }))
    return {
      ...result,
      messages,
      profile,
      pagination: {
        limit: Number(url.searchParams.get('limit') || 100),
        offset: Number(url.searchParams.get('offset') || 0),
        order: url.searchParams.get('order') || 'latest',
        returned: messages.length
      }
    } as T
  }
  return (
    Array.isArray(result.sessions) ? { ...result, sessions: result.sessions.map(session) } : session(result.session)
  ) as T
}
