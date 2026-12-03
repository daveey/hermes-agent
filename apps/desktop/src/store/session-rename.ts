import { atom } from 'nanostores'

import { getSessionMessages } from '@/api/sessions'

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
  role?: null | string
  row_kind?: unknown
  text?: unknown
}

const SHORT_NAME_INSTRUCTIONS =
  'You name chat sessions so the user can find them again in a sidebar. Read the conversation and ' +
  'reply with ONLY a short, recognizable name of 2-4 lowercase words naming its subject (e.g. ' +
  '"hermes shortcuts", "vast gpu cleanup", "tax return review"). No quotes, no punctuation, ' +
  'no explanation. Prefer concrete nouns (project, tool, topic) over verbs.'

const SHORT_NAME_MAX_CHARS = 6000
const SHORT_NAME_PER_MESSAGE = 600

const CONTROL_WRAPPER_RE =
  /<(system-reminder|context|user-context|delegation-context|task-notification|hermes-context)\b[^>]*>[\s\S]*?<\/\1>/gi

function stripControlWrappers(text: string): string {
  return text.replace(CONTROL_WRAPPER_RE, ' ')
}

function extractRowText(row: TranscriptRow): string {
  if (typeof row.text === 'string') {
    return row.text
  }

  if (typeof row.content === 'string') {
    return row.content
  }

  if (Array.isArray(row.content)) {
    return row.content
      .map(part => {
        if (typeof part === 'string') {
          return part
        }

        if (part && typeof part === 'object' && 'text' in part && typeof part.text === 'string') {
          return part.text
        }

        return ''
      })
      .filter(Boolean)
      .join(' ')
  }

  return ''
}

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

    const text = stripControlWrappers(extractRowText(row)).replace(/\s+/g, ' ').trim()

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

function isProfileMismatchError(err: unknown): boolean {
  if (!err || typeof err !== 'object') {
    return false
  }

  const record = err as { data?: { reason?: unknown }; message?: unknown }

  if (record.data?.reason === 'profile_mismatch') {
    return true
  }

  return typeof record.message === 'string' && record.message.includes('profile_mismatch')
}

/**
 * Suggest a 2-4 lowercase-word session name using upstream `getSessionMessages`
 * (`/api/sessions/:id/messages`, Aurora + SQLite compatible) + `llm.oneshot`.
 * Read-only; returns `null` when the transcript has no user/assistant text.
 */
export async function suggestSessionShortName(
  gateway: SuggestRenameGateway,
  sessionId: string,
  profile?: string
): Promise<null | string> {
  const response = await getSessionMessages(sessionId, profile, {
    includeCompacted: true,
    limit: 20,
    order: 'latest'
  })

  const excerpt = buildShortNameExcerpt(response?.messages)

  if (!excerpt.trim()) {
    return null
  }

  const baseParams = {
    input: excerpt,
    instructions: SHORT_NAME_INSTRUCTIONS,
    max_tokens: 128,
    task: 'title_generation'
  }

  let oneshot: { text?: string } | undefined

  if (profile) {
    try {
      oneshot = await gateway.request<{ text?: string }>('llm.oneshot', { ...baseParams, profile }, 45_000)
    } catch (err) {
      if (!isProfileMismatchError(err)) {
        throw err
      }

      oneshot = await gateway.request<{ text?: string }>('llm.oneshot', baseParams, 45_000)
    }
  } else {
    oneshot = await gateway.request<{ text?: string }>('llm.oneshot', baseParams, 45_000)
  }

  return cleanSuggestedName(oneshot?.text)
}
