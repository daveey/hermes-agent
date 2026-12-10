import type { SessionInfo } from '@/hermes'
import { type ChatMessage, stripPendingClarifyProjectionForCache } from '@/lib/chat-messages'
import { $messages, setMessages } from '@/store/session'
import type { SessionProfileRoute } from '@/store/session-request-router'
import {
  loadTranscriptTail,
  saveTranscriptTail,
  type TranscriptTailScope,
  transcriptTailVersion
} from '@/store/transcript-tail-cache'

/** A cached tail is display-only, not history to graft onto: authoritative
 * reads must replace it wholesale, while genuinely rendered history survives. */
export function provisionalReconcileMessages(current: ChatMessage[], provisional: ChatMessage[] | null): ChatMessage[] {
  return provisional !== null && current === provisional ? [] : current
}

export function transcriptRestScope(
  owner: SessionProfileRoute | undefined,
  stored: SessionInfo | undefined,
  ambientConnectionId: string
): TranscriptTailScope | undefined {
  const connectionId = owner ? owner.connectionId : stored?.connection_id || ambientConnectionId
  const profile = owner?.targetProfile || owner?.profile || stored?.profile

  return connectionId ? { connectionId, profile: profile || 'default' } : profile || undefined
}

export function saveSessionTranscriptTail(
  storedSessionId: string,
  messages: ChatMessage[],
  scope: TranscriptTailScope | undefined,
  stored: SessionInfo | undefined,
  options?: { pendingClarifyRequestId?: string; stripPendingClarify?: boolean }
): void {
  const sanitized = options?.stripPendingClarify
    ? stripPendingClarifyProjectionForCache(messages, options.pendingClarifyRequestId)
    : messages

  saveTranscriptTail(storedSessionId, sanitized, scope, { version: transcriptTailVersion(stored) })
}

/** Display-only cache paint: never becomes runtime or persisted-display authority. */
export function provisionalTranscriptPaint(storedSessionId: string, isCurrent: () => boolean) {
  let messages: ChatMessage[] | null = null
  let scopeKey: string | undefined

  return {
    get messages() {
      return messages
    },
    paint(scope: TranscriptTailScope | undefined) {
      if (!isCurrent()) {
        return
      }

      const nextKey = JSON.stringify(scope)

      if (messages !== null && nextKey !== scopeKey) {
        if ($messages.get() === messages) {
          setMessages([])
        }

        messages = null
      }

      scopeKey = nextKey

      // An unknown owner is not permission to read a legacy unscoped entry.
      if (!scope || messages !== null || $messages.get().length > 0) {
        return
      }

      messages = loadTranscriptTail(storedSessionId, scope)

      if (messages) {
        setMessages(messages)
      }
    }
  }
}
