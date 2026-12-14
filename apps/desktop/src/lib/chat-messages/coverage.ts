import { normalizeWs as normalizedText } from './parts'
import type { ChatMessage, ChatMessagePart } from './types'

function sameOccurrencePart(stored: ChatMessagePart, local: ChatMessagePart): boolean {
  if (stored.type === 'tool-call' && local.type === 'tool-call') {
    return Boolean(stored.toolCallId) && stored.toolCallId === local.toolCallId
  }

  if ((stored.type === 'text' || stored.type === 'reasoning') && local.type === stored.type) {
    return normalizedText(stored.text) === normalizedText(local.text)
  }

  return false
}

/** Subtract covered occurrences in an already matched user interval. Tool
 * identity survives hydration's bubble folding and live event reordering.
 * Equal prose alone is not an anchor: a repeated paragraph after the last
 * shared tool is still new output. */
export function withoutCoveredAssistantPrefix(stored: ChatMessage[], local: ChatMessage[]): ChatMessage[] {
  const parts = stored.flatMap(message => (message.role === 'assistant' ? message.parts : []))
  const toolIndex = new Map(
    parts.flatMap((part, index) =>
      part.type === 'tool-call' && part.toolCallId ? [[part.toolCallId, index] as const] : []
    )
  )
  const liveParts = local.flatMap(message => message.parts)
  let nextAnchor = -1
  const covered = new Set<ChatMessagePart>()

  for (let index = liveParts.length - 1; index >= 0; index--) {
    const part = liveParts[index]
    const anchor = part.type === 'tool-call' && part.toolCallId ? toolIndex.get(part.toolCallId) : undefined

    if (anchor !== undefined) {
      covered.add(part)
      nextAnchor = Math.max(nextAnchor, anchor)
    } else if (nextAnchor >= 0 && parts.slice(0, nextAnchor).some(candidate => sameOccurrencePart(candidate, part))) {
      covered.add(part)
    }
  }

  return local.flatMap(message => {
    if (message.role !== 'assistant' || message.error) {
      return [message]
    }

    const remaining = message.parts.filter(part => !covered.has(part))

    return remaining.length === message.parts.length
      ? [message]
      : remaining.length
        ? [{ ...message, parts: remaining }]
        : []
  })
}

/** Transfer segment clocks before removing covered live rows. Durable content
 * and results remain authoritative; local tool starts must not reopen them. */
export function withCoveredAssistantTiming(stored: ChatMessage[], local: ChatMessage[]): ChatMessage[] {
  const live = local.flatMap(message => (message.role === 'assistant' ? message.parts : []))

  return stored.map(message => {
    if (message.role !== 'assistant') {
      return message
    }

    let changed = false
    const parts = message.parts.map(part => {
      const matches = live.filter(candidate => sameOccurrencePart(part, candidate))
      const starts = [part.timestamp, ...matches.map(candidate => candidate.timestamp)].filter(
        (value): value is number => typeof value === 'number' && Number.isFinite(value) && value > 0
      )
      const ends = [part.completedAt, ...matches.map(candidate => candidate.completedAt)].filter(
        (value): value is number => typeof value === 'number' && Number.isFinite(value) && value > 0
      )
      const timestamp = starts.length ? Math.min(...starts) : undefined
      const completedAt = ends.length ? Math.max(...ends) : undefined

      if (timestamp === part.timestamp && completedAt === part.completedAt) {
        return part
      }

      changed = true

      return { ...part, timestamp, completedAt }
    })

    return changed ? { ...message, parts } : message
  })
}
