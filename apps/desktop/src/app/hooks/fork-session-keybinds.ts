import { requestComposerSubmit } from '@/app/chat/composer/focus'
import { setWorkspaceScope } from '@/components/pane-shell/workspace-scope'
import { openMoveToProjectPalette } from '@/store/command-palette'
import { $newChatProfile } from '@/store/profile'
import { reloadAppAndBackend } from '@/store/reload-all'
import { $selectedStoredSessionId, $sessions, sessionMatchesStoredId } from '@/store/session'
import { toggleSessionBlocked } from '@/store/session-blocked'
import { $focusedStoredSessionId } from '@/store/session-focus'
import { openSessionRename } from '@/store/session-rename'
import { nextSidebarSessionId } from '@/store/sidebar-visible-order'

// The session on screen: a focused tile/tab, else the main session
// ($focusedStoredSessionId falls back to $selectedStoredSessionId).
const currentSessionForStep = () => $focusedStoredSessionId.get()

function targetSessionProfile(sessionId: string): string | undefined {
  return $sessions.get().find(s => sessionMatchesStoredId(s, sessionId))?.profile || undefined
}

export function buildForkSessionKeybindHandlers(deps: {
  goToSession: (sessionId: null | string) => void
  startFreshSession: () => void
}): Record<string, () => boolean | undefined | void> {
  const startNewSessionHere = () => {
    setWorkspaceScope('sessions')
    $newChatProfile.set(null)
    deps.startFreshSession()
  }

  return {
    'session.newSameGateway': startNewSessionHere,
    'session.toggleBlocked': () => {
      const sessionId = currentSessionForStep()

      if (!sessionId) {
        return false
      }

      toggleSessionBlocked(sessionId)
    },
    'session.nextNeedsYou': () => deps.goToSession(nextSidebarSessionId(currentSessionForStep(), 1, false)),
    'session.prevNeedsYou': () => deps.goToSession(nextSidebarSessionId(currentSessionForStep(), -1, false)),
    'session.nextSession': () => deps.goToSession(nextSidebarSessionId(currentSessionForStep(), 1, true)),
    'session.prevSession': () => deps.goToSession(nextSidebarSessionId(currentSessionForStep(), -1, true)),
    'session.rename': () => {
      const sessionId = $selectedStoredSessionId.get() || $focusedStoredSessionId.get()

      if (!sessionId) {
        return false
      }

      openSessionRename({ profile: targetSessionProfile(sessionId), sessionId })
    },
    'session.resume': () => requestComposerSubmit('resume', { target: 'active' }),
    'app.reloadAll': () => void reloadAppAndBackend(),
    'session.moveToProject': () => {
      const sessionId = $selectedStoredSessionId.get() || $focusedStoredSessionId.get()

      if (!sessionId) {
        return false
      }

      openMoveToProjectPalette({ profile: targetSessionProfile(sessionId), sessionId })
    }
  }
}
