import { randomUuid } from '@hermes/shared'

import { capabilityScoped, hermesApi } from '@/api/client'
import { translateNow } from '@/i18n'
import { type ChatMessage, textPart } from '@/lib/chat-messages'
import { sanitizeComposerInput } from '@/lib/composer-input-sanitize'
import type { ComposerAttachment } from '@/store/composer'
import { notify } from '@/store/notifications'
import { cardIdForWorkingSession, isStoredTranscriptReadOnly } from '@/store/read-only-transcript'
import { $sessions, resolveComposerSessionKey } from '@/store/session'
import { isSessionOwnerRoute, profileScopeForSessionOwner } from '@/store/session-request-router'
import { knownOwnerForSession } from '@/store/session-states'

import type { SubmitPromptDeps } from './submit'
import type { SubmitTextOptions } from './utils'

type GuidanceDeps = Pick<SubmitPromptDeps, 'getRoutedStoredSessionId' | 'getRuntimeIdForStoredSession' | 'selectedStoredSessionIdRef' | 'updateSessionState'> & {
  scope: NonNullable<SubmitPromptDeps['scope']>
}

/** null means normal submit; a promise means this read-only card consumed the attempt. */
export function interceptCardGuidance(deps: GuidanceDeps, rawText: string, options: SubmitTextOptions | undefined, attachments: ComposerAttachment[]): Promise<boolean> | null {
  const target = options?.storedSessionId ?? deps.getRoutedStoredSessionId() ?? deps.selectedStoredSessionIdRef.current
  const cardId = cardIdForWorkingSession(target)

  if (!target || !cardId || !isStoredTranscriptReadOnly(target)) {
    return null
  }

  // Match the normal submit pipeline's composer drift prong before any POST:
  // delayed composer middleware may finish after the route moved to another card.
  if (options?.composerScope != null && options.composerScope !== resolveComposerSessionKey(target, $sessions.get())) {
    return Promise.resolve(false)
  }

  if (attachments.length) {
    notify({ kind: 'warning', message: translateNow('desktop.cardSteeringTextOnly') })

    return Promise.resolve(false)
  }

  const text = sanitizeComposerInput(rawText).trim()

  if (!text) {
    return Promise.resolve(false)
  }

  const runtime = options?.sessionId ?? deps.getRuntimeIdForStoredSession(target)
  const selected = deps.selectedStoredSessionIdRef.current

  return submitCardGuidance(target, cardId, text, update => {
    if (runtime) {
      deps.updateSessionState(runtime, state => ({ ...state, messages: update(state.messages) }), target)
    } else if (selected === target && deps.selectedStoredSessionIdRef.current === target) {
      deps.scope.setMessages(update)
    }
  })
}

interface SteeringReceipt {
  ok: boolean
  card_id: string
  mode: 'ask_resolved' | 'comment_steered'
}

// A key includes the gateway/profile: equal card ids on two backends are not one send.
const inFlight = new Set<string>()

/** No session.resume/prompt.submit: only the supervised card owner may run this work. */
export async function submitCardGuidance(
  storedSessionId: string,
  cardId: string,
  text: string,
  paint: (update: (messages: ChatMessage[]) => ChatMessage[]) => void
): Promise<boolean> {
  const owner = knownOwnerForSession(storedSessionId)

  // Read-only also includes owner-resolution refusals. A bare profile or the
  // window's ambient backend cannot authorize a write for this transcript.
  if (!isSessionOwnerRoute(owner) || !owner.connectionId.trim() || !(owner.targetProfile ?? owner.profile).trim()) {
    notify({ kind: 'error', message: translateNow('desktop.cardSteeringFailed') })

    return false
  }

  const scope = capabilityScoped(profileScopeForSessionOwner(owner))
  const key = JSON.stringify([scope.connectionId, scope.profile, storedSessionId])

  if (inFlight.has(key)) {
    return false
  }

  inFlight.add(key)
  const id = `user-card-guidance-${randomUuid()}`
  const message: ChatMessage = { id, role: 'user', parts: [textPart(text)], timestamp: Date.now() / 1000 }
  paint(messages => [...messages, message])

  try {
    const result = await hermesApi<SteeringReceipt>({
      ...scope,
      path: '/api/plugins/session-panel/steer-card',
      method: 'POST',
      body: { card_id: cardId, text, actor: 'human:desktop' },
      timeoutMs: 30_000
    })

    if (result?.ok !== true || result.card_id !== cardId || !['ask_resolved', 'comment_steered'].includes(result.mode)) {
      throw new Error('Unconfirmed card steering receipt')
    }
  } catch {
    // This endpoint has no idempotency key. Never replay an uncertain POST.
    paint(messages => messages.filter(message => message.id !== id))
    notify({ kind: 'error', message: translateNow('desktop.cardSteeringFailed') })

    return false
  } finally {
    inFlight.delete(key)
  }

  notify({ kind: 'success', message: translateNow('desktop.cardSteeringSent') })

  return true
}
