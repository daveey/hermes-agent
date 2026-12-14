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

interface Coverage {
  /** Live parts already represented by a durable occurrence. */
  covered: Set<ChatMessagePart>
  /** Live prose/reasoning parts proven to be a durable part's own occurrence. */
  proseMatch: Map<ChatMessagePart, ChatMessagePart>
}

/** Pair live parts with durable occurrences in one matched user interval.
 * Tools pair by id. Prose pairs one-to-one, inside the tool-delimited durable
 * segment that ends at the nearest following shared tool, so a repeated
 * paragraph can neither consume two occurrences nor cross a tool boundary.
 * Prose after the last shared tool is never an anchor: it is new output. */
function coverage(stored: ChatMessage[], local: ChatMessage[]): Coverage {
  const parts = stored.flatMap(message => (message.role === 'assistant' ? message.parts : []))

  const toolIndex = new Map(
    parts.flatMap((part, index) =>
      part.type === 'tool-call' && part.toolCallId ? [[part.toolCallId, index] as const] : []
    )
  )

  const liveParts = local.flatMap(message => (message.role === 'assistant' && !message.error ? message.parts : []))
  const covered = new Set<ChatMessagePart>()
  const proseMatch = new Map<ChatMessagePart, ChatMessagePart>()
  const used = new Set<number>()
  let window: readonly [number, number] | undefined

  for (let index = liveParts.length - 1; index >= 0; index--) {
    const part = liveParts[index]
    const anchor = part.type === 'tool-call' && part.toolCallId ? toolIndex.get(part.toolCallId) : undefined

    if (anchor !== undefined) {
      covered.add(part)
      window = [parts.slice(0, anchor).findLastIndex(candidate => candidate.type === 'tool-call'), anchor]

      continue
    }

    if (part.type === 'tool-call') {
      // Even an unpersisted tool separates occurrences; never match prose
      // across it against the following shared tool's durable segment.
      window = undefined
    }

    if (!window) {
      continue
    }

    const [lower, upper] = window
    let match = -1

    for (let candidate = upper - 1; candidate > lower; candidate--) {
      if (!used.has(candidate) && sameOccurrencePart(parts[candidate], part)) {
        match = candidate

        break
      }
    }

    if (match >= 0) {
      used.add(match)
      covered.add(part)
      proseMatch.set(part, parts[match])
    }
  }

  return { covered, proseMatch }
}

/** Subtract covered occurrences in an already matched user interval. Tool
 * identity survives hydration's bubble folding and live event reordering. */
export function withoutCoveredAssistantPrefix(stored: ChatMessage[], local: ChatMessage[]): ChatMessage[] {
  const { covered } = coverage(stored, local)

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

const clock = (value: number | undefined): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value > 0

/** Transfer segment clocks before removing covered live rows. Durable content
 * and results remain authoritative; local tool starts must not reopen them.
 * Tool clocks follow tool ids; prose clocks only follow a proven covered
 * occurrence, never equal text elsewhere in the turn. */
export function withCoveredAssistantTiming(stored: ChatMessage[], local: ChatMessage[]): ChatMessage[] {
  const live = local.flatMap(message => (message.role === 'assistant' ? message.parts : []))
  const { proseMatch } = coverage(stored, local)
  const proven = new Map<ChatMessagePart, ChatMessagePart[]>()

  for (const [livePart, storedPart] of proseMatch) {
    proven.set(storedPart, [...(proven.get(storedPart) ?? []), livePart])
  }

  return stored.map(message => {
    if (message.role !== 'assistant') {
      return message
    }

    let changed = false

    const parts = message.parts.map(part => {
      const matches =
        part.type === 'tool-call'
          ? live.filter(candidate => sameOccurrencePart(part, candidate))
          : (proven.get(part) ?? [])

      const starts = [part.timestamp, ...matches.map(candidate => candidate.timestamp)].filter(clock)
      const ends = [part.completedAt, ...matches.map(candidate => candidate.completedAt)].filter(clock)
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
