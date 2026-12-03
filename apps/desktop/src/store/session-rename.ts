import { atom } from 'nanostores'

/** Session the global rename dialog (⌘⇧E) edits; null = closed. */
export interface SessionRenameTarget {
  profile?: string
  sessionId: string
}

export const $sessionRenameTarget = atom<SessionRenameTarget | null>(null)

export function openSessionRename(target: SessionRenameTarget): void {
  $sessionRenameTarget.set(target)
}

export function closeSessionRename(): void {
  $sessionRenameTarget.set(null)
}

export interface SuggestRenameGateway {
  request: <T = unknown>(method: string, params?: Record<string, unknown>, timeoutMs?: number) => Promise<T>
}

interface TranscriptRow {
  content?: unknown
  role?: string
  row_kind?: string
  text?: null | string
}

const SHORT_NAME_INSTRUCTIONS =
  'You name chat sessions so the user can find them again in a sidebar. Read the conversation and ' +
  'reply with ONLY a short, recognizable name of 2-4 lowercase words naming its subject (e.g. ' +
  '"hermes shortcuts", "vast gpu cleanup", "tax return review"). No quotes, no punctuation, ' +
  'no explanation. Prefer concrete nouns (project, tool, topic) over verbs.'

const SHORT_NAME_MAX_CHARS = 6000
const SHORT_NAME_PER_MESSAGE = 600

export function buildShortNameExcerpt(rows: readonly TranscriptRow[] | null | undefined): string {
  const turns: string[] = []

  for (const row of rows ?? []) {
    if (!row || row.row_kind === 'compaction') {
      continue
    }

    const role = row.role ?? ''

    if (role !== 'user' && role !== 'assistant') {
      continue
    }

    const raw = typeof row.text === 'string' ? row.text : typeof row.content === 'string' ? row.content : ''
    const text = raw.replace(/\s+/g, ' ').trim()

    if (text) {
      turns.push(`${role}: ${text.slice(0, SHORT_NAME_PER_MESSAGE)}`)
    }
  }

  const picked = turns.length <= 10 ? turns : [...turns.slice(0, 4), '…', ...turns.slice(-6)]

  return picked.join('\n').slice(0, SHORT_NAME_MAX_CHARS)
}

export function cleanSuggestedName(raw: null | string | undefined): null | string {
  let text = (raw ?? '').trim()

  if (!text) {
    return null
  }

  if (text.startsWith('{')) {
    try {
      const parsed = JSON.parse(text) as { title?: unknown }

      if (typeof parsed.title === 'string') {
        text = parsed.title.trim()
      }
    } catch {
      // fall through to plain-text cleanup
    }
  }

  const firstLine = text.split(/\r?\n/).find(line => line.trim()) ?? ''

  const cleaned = firstLine
    .trim()
    .replace(/^["'`“”‘’]+|["'`“”‘’.,:;!?]+$/g, '')
    .trim()

  if (!cleaned) {
    return null
  }

  const words = cleaned.toLowerCase().split(/\s+/).filter(Boolean)

  return words.slice(0, 5).join(' ') || null
}

/**
 * Suggest a 2-4 lowercase-word session name using upstream `session.transcript` + `llm.oneshot`.
 * Read-only and fails open (returns `null` on empty transcript or error).
 */
export async function suggestSessionShortName(
  gateway: SuggestRenameGateway,
  sessionId: string,
  profile?: string
): Promise<null | string> {
  const profileParam = profile ? { profile } : {}

  const transcript = await gateway.request<{ rows?: TranscriptRow[] }>(
    'session.transcript',
    { limit: 20, order: 'latest', session_id: sessionId, ...profileParam },
    15_000
  )

  const excerpt = buildShortNameExcerpt(transcript?.rows)

  if (!excerpt.trim()) {
    return null
  }

  const oneshot = await gateway.request<{ text?: string }>(
    'llm.oneshot',
    {
      input: excerpt,
      instructions: SHORT_NAME_INSTRUCTIONS,
      max_tokens: 128,
      task: 'title_generation',
      ...profileParam
    },
    45_000
  )

  return cleanSuggestedName(oneshot?.text)
}
