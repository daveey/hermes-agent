// Thin client for the Aurora control plane's drawer state (`/v1/state`, `/v1/state/stream`,
// `/v1/state/actions`).
// Aurora owns the board; the desktop only renders its snapshot and posts operator actions.
import { desktopRum, type RumReason } from './rum'

export type AuroraCardStatus =
  'triage' | 'todo' | 'ready' | 'running' | 'blocked' | 'review' | 'scheduled' | 'done' | 'archived' | string

export interface AuroraCard {
  id: string
  title: string
  status: AuroraCardStatus
  priority?: number
  session_id?: string | null
  block_kind?: string | null
  human_request?: unknown
  available_actions?: string[]
  updated_at?: number | string
  owning_session_id?: string | null
}

export interface AuroraSessionSummary {
  id: string
  title?: string
  status?: string
  card_ids?: string[]
}

export interface AuroraState {
  version: number
  cards: AuroraCard[]
  sessions: AuroraSessionSummary[]
}

export type OperatorAction = 'release' | 'archive'
// Release and Archive are always offered: an operator must be able to free or bury any card,
// whatever its status or the server's advertised `available_actions`.
export const OPERATOR_ACTIONS: readonly OperatorAction[] = ['release', 'archive']

export const EMPTY_STATE: AuroraState = { version: 0, cards: [], sessions: [] }

type FetchLike = (input: string, init?: RequestInit) => Promise<Response>

export interface AuroraClientOptions {
  baseUrl: string
  token?: string | null
  fetchImpl?: FetchLike
}

function headers(token?: string | null, json = false): Record<string, string> {
  const out: Record<string, string> = { Accept: 'application/json' }

  if (json) {
    out['Content-Type'] = 'application/json'
  }

  if (token) {
    out.Authorization = `Bearer ${token}`
  }

  return out
}

function root(baseUrl: string): string {
  return baseUrl.replace(/\/+$/, '')
}

type Rec = Record<string, unknown>

function asRec(v: unknown): Rec | null {
  return v && typeof v === 'object' && !Array.isArray(v) ? (v as Rec) : null
}

// Live Aurora cards link their session as `owning_session_id`; the drawer reads `session_id`.
export function normalizeCard(raw: unknown): AuroraCard | null {
  const c = asRec(raw)

  if (!c || typeof c.id !== 'string') {
    return null
  }

  const session = c.session_id ?? c.owning_session_id ?? null

  return { ...(c as unknown as AuroraCard), session_id: typeof session === 'string' ? session : null }
}

// Live sessions carry their id and title under `identity`.
function normalizeSession(raw: unknown): AuroraSessionSummary | null {
  const s = asRec(raw)
  const identity = asRec(s?.identity)
  const id = s?.id ?? identity?.id

  if (!s || typeof id !== 'string') {
    return null
  }

  const title = s.title ?? identity?.title

  return { ...(s as unknown as AuroraSessionSummary), id, title: typeof title === 'string' ? title : undefined }
}

// Live `/v1/state` is `{cursor, computed_at, sessions, open_cards, lanes}`; `version`/`cards` are
// still accepted so an older Aurora (or a test double) renders the same.
export function normalizeState(raw: unknown): AuroraState {
  const obj = asRec(raw) ?? {}
  const version = typeof obj.cursor === 'number' ? obj.cursor : typeof obj.version === 'number' ? obj.version : 0
  const cards = Array.isArray(obj.open_cards) ? obj.open_cards : Array.isArray(obj.cards) ? obj.cards : []
  const sessions = Array.isArray(obj.sessions) ? obj.sessions : []

  return {
    version,
    cards: cards.map(normalizeCard).filter((c): c is AuroraCard => c !== null),
    sessions: sessions.map(normalizeSession).filter((x): x is AuroraSessionSummary => x !== null)
  }
}

export async function fetchAuroraState(opts: AuroraClientOptions, sessionId?: string): Promise<AuroraState> {
  const finish = desktopRum.time('board_load')
  const f = opts.fetchImpl ?? fetch
  const q = sessionId ? `?session=${encodeURIComponent(sessionId)}` : ''
  const res = await f(`${root(opts.baseUrl)}/v1/state${q}`, { headers: headers(opts.token) })

  if (!res.ok) {
    throw new Error(`Aurora /v1/state HTTP ${res.status}`)
  }

  const state = normalizeState(await res.json())
  finish()

  return state
}

/** Exact card detail also works after the card leaves the open-card inventory. */
export async function fetchAuroraCard(opts: AuroraClientOptions, cardId: string, signal?: AbortSignal): Promise<AuroraCard | null> {
  const res = await (opts.fetchImpl ?? fetch)(`${root(opts.baseUrl)}/v1/cards/${encodeURIComponent(cardId)}`, {
    headers: headers(opts.token),
    signal
  })

  if (!res.ok) {
    throw new Error(`Aurora card HTTP ${res.status}`)
  }

  return normalizeCard(asRec(await res.json())?.card)
}

export async function postAuroraAction(
  opts: AuroraClientOptions,
  action: string,
  cardId: string,
  note?: string
): Promise<AuroraState | null> {
  const f = opts.fetchImpl ?? fetch

  const res = await f(`${root(opts.baseUrl)}/v1/state/actions`, {
    method: 'POST',
    headers: headers(opts.token, true),
    body: JSON.stringify({ action, card_id: cardId, actor: 'desktop', note: note ?? null })
  })

  if (!res.ok) {
    throw new Error(`Aurora ${action} ${cardId} failed: HTTP ${res.status}`)
  }

  const body = (await res.json().catch(() => null)) as { state?: unknown } | null

  return body?.state ? normalizeState(body.state) : null
}

const REMOVED = /\.(deleted|removed)$/

function upsert(state: AuroraState, version: number, card: AuroraCard): AuroraState {
  return { ...state, version, cards: [...state.cards.filter(c => c.id !== card.id), card] }
}

// Apply one stream message. Live Aurora (`/v1/state/stream`) sends one `snapshot`
// (`{cursor, open_cards, ...}`) and then `delta` frames
// (`{seq, event_type, entity_type, card_id, card, session, payload}`). The older `card` /
// `card_removed` frames are still understood. Frames at or below the current cursor are ignored,
// so a late frame cannot roll the drawer back.
export function applyStateEvent(state: AuroraState, event: string, data: unknown): AuroraState {
  if (event === 'snapshot') {
    const next = normalizeState(data)

    return next.version >= state.version ? next : state
  }

  const d = asRec(data) ?? {}

  if (event === 'delta') {
    const seq = typeof d.seq === 'number' ? d.seq : state.version + 1

    if (seq <= state.version) {
      return state
    }

    const type = typeof d.event_type === 'string' ? d.event_type : ''
    const cardId = typeof d.card_id === 'string' ? d.card_id : null

    if (cardId && REMOVED.test(type)) {
      return { ...state, version: seq, cards: state.cards.filter(c => c.id !== cardId) }
    }

    const card = normalizeCard(d.card)

    return card ? upsert(state, seq, card) : { ...state, version: seq }
  }

  const version = typeof d.version === 'number' ? d.version : state.version + 1

  if (version < state.version) {
    return state
  }

  if (event === 'card') {
    const card = normalizeCard(d.card)

    return card ? upsert(state, version, card) : state
  }

  if (event === 'card_removed' && typeof d.card_id === 'string') {
    return { ...state, version, cards: state.cards.filter(c => c.id !== d.card_id) }
  }

  return state
}

export interface SseFrame {
  event: string
  id?: string
  data: unknown
}

// Split a `text/event-stream` buffer into complete frames. Returns the frames and the unparsed tail.
export function parseSseChunk(buffer: string): { frames: SseFrame[]; rest: string } {
  const blocks = buffer.replace(/\r\n?/g, '\n').split('\n\n')
  const rest = blocks.pop() ?? ''
  const frames: SseFrame[] = []

  for (const block of blocks) {
    let event = 'message'
    let id: string | undefined
    const data: string[] = []

    for (const line of block.split('\n')) {
      if (!line || line.startsWith(':')) {
        continue
      }

      const i = line.indexOf(':')
      const field = i < 0 ? line : line.slice(0, i)
      const value = i < 0 ? '' : line.slice(i + 1).replace(/^ /, '')

      if (field === 'data') {
        data.push(value)
      } else if (field === 'event') {
        event = value
      } else if (field === 'id') {
        id = value
      }
    }

    if (data.length) {
      const text = data.join('\n')
      let parsed: unknown = text

      try {
        parsed = JSON.parse(text)
      } catch {
        // keep the raw text
      }

      frames.push({ event, id, data: parsed })
    }
  }

  return { frames, rest }
}

// Subscribe to `GET /v1/state/stream`. This is fetch-streamed SSE, not EventSource: Aurora only
// accepts the bearer token as an Authorization header, which EventSource cannot send. It
// reconnects with backoff, resuming from `Last-Event-ID`. Returns an unsubscribe function.
export function subscribeAuroraState(
  opts: AuroraClientOptions,
  onEvent: (event: string, data: unknown) => void,
  _sessionId?: string,
  retryMs = 1000
): () => void {
  const f = opts.fetchImpl ?? fetch
  const ctrl = new AbortController()
  const url = `${root(opts.baseUrl)}/v1/state/stream`

  const run = async () => {
    let lastId: string | undefined
    let backoff = retryMs

    while (!ctrl.signal.aborted) {
      let reason: RumReason = 'transport_error'

      try {
        const h = headers(opts.token)
        h.Accept = 'text/event-stream'

        if (lastId) {
          h['Last-Event-ID'] = lastId
        }

        const res = await f(url, { headers: h, signal: ctrl.signal })

        if (!res.ok || !res.body) {
          reason = !res.ok ? 'http_error' : 'missing_body'
          throw new Error(`Aurora /v1/state/stream HTTP ${res.status}`)
        }

        backoff = retryMs
        const reader = res.body.getReader()
        const decoder = new TextDecoder()
        let buffer = ''

        for (;;) {
          const { done, value } = await reader.read()

          if (done) {
            reason = 'eof'

            break
          }

          const parsed = parseSseChunk(buffer + decoder.decode(value, { stream: true }))
          buffer = parsed.rest

          for (const frame of parsed.frames) {
            lastId = frame.id ?? lastId

            if (!ctrl.signal.aborted) {
              onEvent(frame.event, frame.data)
            }
          }
        }
      } catch {
        // fall through to the reconnect delay (or exit when aborted)
      }

      if (ctrl.signal.aborted) {
        return
      }

      desktopRum.reconnect(reason)
      await new Promise(resolve => setTimeout(resolve, backoff))
      backoff = Math.min(backoff * 2, 30_000)
    }
  }

  void run()

  return () => ctrl.abort()
}

export interface DrawerSections {
  kanban: AuroraCard[]
  blocked: AuroraCard[]
  session: AuroraCard[]
}

const OPEN = new Set(['triage', 'todo', 'ready', 'running', 'review', 'scheduled'])

export function drawerSections(state: AuroraState, sessionId?: string): DrawerSections {
  const byPriority = (a: AuroraCard, b: AuroraCard) => (b.priority ?? 0) - (a.priority ?? 0)

  return {
    kanban: state.cards.filter(c => OPEN.has(c.status)).sort(byPriority),
    blocked: state.cards.filter(c => c.status === 'blocked').sort(byPriority),
    session: sessionId ? state.cards.filter(c => c.session_id === sessionId).sort(byPriority) : []
  }
}

export function cardActions(card: AuroraCard): string[] {
  const extra = (card.available_actions ?? []).filter(a => !OPERATOR_ACTIONS.includes(a as OperatorAction))

  return [...OPERATOR_ACTIONS, ...extra]
}
