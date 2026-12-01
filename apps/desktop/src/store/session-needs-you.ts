import { atom } from 'nanostores'

import { useStoresSelector } from '@/lib/use-session-slice'
import { $clarifyRequests, type ClarifyRequest } from '@/store/clarify'
import { $sessionStates } from '@/store/session-states'
import type { SessionInfo } from '@/types/hermes'

export const SESSION_PANEL_NEEDS_YOU_EVENT = 'hermes:session-panel-needs-you'

export interface SessionPanelNeedsYouEntry {
  count: number
  questions: string[]
}

const MAX_ENTRIES = 512

/** [daveey] Live NEEDS YOU counts reported by the Session Panel plugin, keyed by `connectionId\0profile\0sessionId`. */
export const $sessionPanelNeedsYou = atom<ReadonlyMap<string, SessionPanelNeedsYouEntry>>(new Map())

const scopeKey = (connectionId: string | undefined, profile: string | undefined, sessionId: string): string =>
  `${connectionId ?? ''}\u0000${profile || 'default'}\u0000${sessionId}`

export function setSessionPanelNeedsYou(detail: {
  connectionId?: string
  count?: number
  lineage?: string[]
  profile?: string
  questions?: string[]
  session?: string
}): void {
  const session = typeof detail?.session === 'string' ? detail.session : ''

  if (!session) {
    return
  }

  const connectionId = typeof detail.connectionId === 'string' ? detail.connectionId : ''
  const profile = typeof detail.profile === 'string' && detail.profile ? detail.profile : 'default'
  const count = Math.max(0, Number(detail.count) || 0)

  const questions = Array.isArray(detail.questions)
    ? detail.questions.filter((q): q is string => typeof q === 'string' && q.trim().length > 0).slice(0, 5)
    : []

  const ids = [session, ...(Array.isArray(detail.lineage) ? detail.lineage.filter(x => typeof x === 'string' && x) : [])]
  const next = new Map($sessionPanelNeedsYou.get())

  for (const id of ids) {
    const key = scopeKey(connectionId, profile, id)

    if (count > 0) {
      next.delete(key)
      next.set(key, { count, questions })
    } else {
      next.delete(key)
    }
  }

  while (next.size > MAX_ENTRIES) {
    next.delete(next.keys().next().value!)
  }

  $sessionPanelNeedsYou.set(next)
}

export function resetSessionPanelNeedsYouForTests(): void {
  $sessionPanelNeedsYou.set(new Map())
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener(SESSION_PANEL_NEEDS_YOU_EVENT, event => {
    const custom = event as CustomEvent<Parameters<typeof setSessionPanelNeedsYou>[0]>

    if (custom?.detail && typeof custom.detail === 'object') {
      setSessionPanelNeedsYou(custom.detail)
    }
  })
}

type NeedsYouRow = Partial<Pick<SessionInfo, 'connection_id' | 'id' | 'needs_you' | 'profile'>>

/**
 * Resolve any open human-decision ask for this session from:
 * 1) authoritative backend `session.needs_you`
 * 2) live Session Panel `NEEDS YOU` model (`$sessionPanelNeedsYou`)
 * 3) open in-chat `clarify` prompt (`$clarifyRequests` + `$sessionStates`)
 *
 * Returns `null` when no ask is open; otherwise returns a tooltip string (possibly empty if ask has no text).
 */
export function openNeedsYouSummary(
  session: NeedsYouRow | null | undefined,
  storedSessionId: null | string | undefined,
  panelMap: ReadonlyMap<string, SessionPanelNeedsYouEntry> = $sessionPanelNeedsYou.get(),
  clarifyRequests: Record<string, ClarifyRequest> = $clarifyRequests.get(),
  sessionStates: ReturnType<typeof $sessionStates.get> = $sessionStates.get()
): null | string {
  const id = session?.id ?? storedSessionId ?? ''

  if (!id) {
    return null
  }

  if (Array.isArray(session?.needs_you) && session.needs_you.length > 0) {
    return session.needs_you
      .map(ask => ask?.question?.trim())
      .filter((q): q is string => Boolean(q))
      .join('\n')
  }

  if (panelMap.size > 0) {
    const exact = panelMap.get(scopeKey(session?.connection_id, session?.profile, id))

    if (exact && exact.count > 0) {
      return exact.questions.join('\n')
    }

    // Fallback if the row didn't carry connection_id (e.g. local primary row).
    if (!session?.connection_id) {
      const suffix = `\u0000${session?.profile || 'default'}\u0000${id}`

      for (const [key, entry] of panelMap) {
        if (key.endsWith(suffix) && entry.count > 0) {
          return entry.questions.join('\n')
        }
      }
    }
  }

  const clarifyEntries = Object.values(clarifyRequests)

  if (clarifyEntries.length > 0) {
    for (const req of clarifyEntries) {
      const runtimeId = req?.sessionId

      if (!runtimeId) {
        continue
      }

      if (runtimeId === id || sessionStates[runtimeId]?.storedSessionId === id) {
        return req.questions
          .map(q => q?.question?.trim())
          .filter((q): q is string => Boolean(q))
          .join('\n')
      }
    }
  }

  return null
}

/** Reactive hook returning a non-null summary string when an open NEEDS YOU / clarify ask exists, else `null`. */
export function useSessionNeedsYou(
  session: NeedsYouRow | null | undefined,
  storedSessionId: null | string | undefined
): null | string {
  return useStoresSelector([$sessionPanelNeedsYou, $clarifyRequests, $sessionStates], () =>
    openNeedsYouSummary(session, storedSessionId, $sessionPanelNeedsYou.get(), $clarifyRequests.get(), $sessionStates.get())
  )
}
