import { useCallback, useEffect } from 'react'
import type { NavigateFunction } from 'react-router'

import { openSession } from '@/app/open-session'
import {
  dispatchArchiveHotkey,
  nextSessionOpenerFor,
  registerNextSessionOpener
} from '@/store/archive-hotkey'
import { $selectedStoredSessionId } from '@/store/session'
import { $focusedStoredSessionId } from '@/store/session-focus'
import { nextSidebarSessionId } from '@/store/sidebar-visible-order'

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
          fromId => nextSidebarSessionId(fromId, 1, false, true),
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

    const next = nextSidebarSessionId(sessionId, 1, false, true)
    const onDeselect = next && next !== sessionId ? () => openSession(next, navigate) : undefined

    dispatchArchiveHotkey(sessionId, {
      archive: (id, { onDeselect: step }) => archiveSession(id, undefined, { onDeselect: step }),
      focusedId,
      onDeselect
    })
  }, [archiveSession, navigate])
}
