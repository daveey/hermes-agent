import { useCallback, useEffect } from 'react'
import type { NavigateFunction } from 'react-router'

import { openSession } from '@/app/open-session'
import {
  dispatchArchiveHotkey,
  nextSessionOpenerFor,
  registerNextSessionOpener
} from '@/store/archive-hotkey'
import { $selectedStoredSessionId, $sessions } from '@/store/session'
import { $focusedStoredSessionId } from '@/store/session-focus'

const STEP_STRIPES = new Set(['attention', 'done', 'stuck'])

function nextDomSidebarSessionId(currentId: string): null | string {
  const rows =
    typeof document !== 'undefined'
      ? [...document.querySelectorAll<HTMLElement>('[data-sidebar-session-id]')]
      : []

  const seen = new Set<string>()
  const order: { id: string; striped: boolean }[] = []

  for (const row of rows) {
    const id = row.dataset.sidebarSessionId

    if (id && !seen.has(id)) {
      seen.add(id)
      order.push({ id, striped: STEP_STRIPES.has(row.dataset.sidebarStripe ?? '') })
    }
  }

  if (order.length === 0) {
    for (const session of $sessions.get()) {
      if (!seen.has(session.id)) {
        seen.add(session.id)
        order.push({ id: session.id, striped: false })
      }
    }
  }

  const n = order.length

  if (n === 0) {
    return null
  }

  const at = order.findIndex(entry => entry.id === currentId)
  const start = at >= 0 ? at : -1
  let plainFallback: null | string = null

  for (let step = 1; step <= n; step += 1) {
    const candidate = order[(start + step) % n]

    if (candidate.id === currentId) {
      continue
    }

    if (candidate.striped) {
      return candidate.id
    }

    if (plainFallback === null) {
      plainFallback = candidate.id
    }
  }

  return plainFallback
}

/** Archive the selected (else focused) session via `⌘⇧A`, delegating first to
 *  plugin archive handlers (e.g. Inbox) and advancing to the next visible
 *  sidebar session (status-striped first, else plain neighbour). */
export function useArchiveHotkey(
  archiveSession: (storedSessionId: string, ownerRow?: undefined, options?: { onDeselect?: () => void }) => unknown,
  navigate: NavigateFunction
): () => void {
  useEffect(
    () =>
      registerNextSessionOpener(
        nextSessionOpenerFor(
          fromId => nextDomSidebarSessionId(fromId),
          next => openSession(next, navigate)
        )
      ),
    [navigate]
  )

  return useCallback(() => {
    const selectedId = $selectedStoredSessionId.get()
    const focusedId = $focusedStoredSessionId.get()
    const sessionId = selectedId || focusedId

    if (!sessionId) {
      return
    }

    const next = nextDomSidebarSessionId(sessionId)
    const onDeselect = next && next !== sessionId ? () => openSession(next, navigate) : undefined

    dispatchArchiveHotkey(sessionId, {
      archive: (id, { onDeselect: step }) => archiveSession(id, undefined, { onDeselect: step }),
      focusedId,
      onDeselect
    })
  }, [archiveSession, navigate])
}
