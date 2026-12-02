import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { AuroraDrawer } from '@/components/aurora-drawer'
import {
  applyStateEvent,
  cardActions,
  drawerSections,
  EMPTY_STATE,
  normalizeState,
  parseSseChunk
} from '@/lib/aurora-state'

// A mock Aurora with the live shapes: GET /v1/state is `{cursor, computed_at, sessions,
// open_cards, lanes}`, GET /v1/state/stream is fetch-streamed SSE (`snapshot`, then `delta`
// frames), and POST /v1/state/actions.
const snapshot = {
  cursor: 3,
  computed_at: '2026-12-01T00:00:00Z',
  open_cards: [
    { id: 't_run', title: 'Running card', status: 'running', priority: 5, owning_session_id: 's1' },
    { id: 't_blk', title: 'Blocked card', status: 'blocked', available_actions: ['unblock'] },
    { id: 't_done', title: 'Done card', status: 'done', owning_session_id: 's1' }
  ],
  sessions: [{ identity: { id: 's1', title: 'Session one' }, flags: {}, turn: {} }],
  lanes: [{ name: 'hermes' }]
}

function delta(seq: number, card: Record<string, unknown>, eventType = 'card.updated') {
  return { seq, event_type: eventType, entity_type: 'card', entity_id: card.id, card_id: card.id, card, payload: {} }
}

// A controllable text/event-stream body.
class FakeStream {
  static last: FakeStream | null = null
  controller!: ReadableStreamDefaultController<Uint8Array>
  body = new ReadableStream<Uint8Array>({ start: c => void (this.controller = c) })
  constructor() {
    FakeStream.last = this
  }
  emit(event: string, data: unknown, id?: number) {
    const frame = `${id === undefined ? '' : `id: ${id}\n`}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`
    this.controller.enqueue(new TextEncoder().encode(frame))
  }
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

describe('aurora-state', () => {
  it('normalizes the live snapshot and splits cards into kanban / blocked / session drawers', () => {
    const st = normalizeState(snapshot)
    expect(st.version).toBe(3)
    expect(st.sessions).toMatchObject([{ id: 's1', title: 'Session one' }])
    const s = drawerSections(st, 's1')
    expect(s.kanban.map(c => c.id)).toEqual(['t_run'])
    expect(s.blocked.map(c => c.id)).toEqual(['t_blk'])
    expect(s.session.map(c => c.id)).toEqual(['t_run', 't_done'])
  })

  it('always offers release and archive first, then server extras', () => {
    expect(cardActions({ id: 'x', title: '', status: 'done' })).toEqual(['release', 'archive'])
    expect(cardActions({ id: 'x', title: '', status: 'blocked', available_actions: ['archive', 'unblock'] })).toEqual([
      'release',
      'archive',
      'unblock'
    ])
  })

  it('applies live deltas by seq and ignores stale frames', () => {
    let s = applyStateEvent(EMPTY_STATE, 'snapshot', snapshot)
    s = applyStateEvent(s, 'delta', delta(4, { id: 't_new', title: 'New', status: 'ready', owning_session_id: 's1' }))
    expect(s.cards.find(c => c.id === 't_new')?.session_id).toBe('s1')
    s = applyStateEvent(s, 'delta', delta(5, { id: 't_run' }, 'card.deleted'))
    expect(s.cards.map(c => c.id)).not.toContain('t_run')
    expect(applyStateEvent(s, 'delta', delta(5, { id: 't_late', title: 'Late', status: 'ready' }))).toBe(s)
    expect(applyStateEvent(s, 'snapshot', { ...snapshot, cursor: 1 })).toBe(s)
    // session-only deltas advance the cursor without touching cards
    expect(applyStateEvent(s, 'delta', { seq: 6, event_type: 'session.updated', entity_type: 'session' }).version).toBe(
      6
    )
  })

  it('parses SSE frames split across chunks', () => {
    const first = parseSseChunk(': hi\n\nid: 7\nevent: delta\ndata: {"seq"')
    expect(first.frames).toEqual([])
    const second = parseSseChunk(first.rest + ': 7}\r\n\r\nevent: snapshot\ndata: x\n\n')
    expect(second.frames).toEqual([
      { event: 'delta', id: '7', data: { seq: 7 } },
      { event: 'snapshot', id: undefined, data: 'x' }
    ])
  })
})

describe('AuroraDrawer', () => {
  const calls: { url: string; init?: RequestInit }[] = []

  beforeEach(() => {
    FakeStream.last = null
  })

  beforeEach(() => {
    calls.length = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url, init })

        if (url.endsWith('/v1/state/actions')) {
          const body = JSON.parse(String(init?.body))
          const open_cards = snapshot.open_cards.filter(c => !(body.action === 'archive' && c.id === body.card_id))

          return json({ ok: true, state: { ...snapshot, cursor: 10, open_cards } })
        }

        if (url.endsWith('/v1/state/stream')) {
          return new Response(new FakeStream().body, { headers: { 'Content-Type': 'text/event-stream' } })
        }

        return json(snapshot)
      })
    )
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('renders the Aurora snapshot with always-visible Release/Archive, streams, and posts actions', async () => {
    render(
      <AuroraDrawer client={{ baseUrl: 'http://aurora.test/', token: 'tok' }} initialTab="blocked" sessionId="s1" />
    )
    await screen.findByText('Blocked card')
    expect(calls[0].url).toBe('http://aurora.test/v1/state?session=s1')
    expect((calls[0].init?.headers as Record<string, string>).Authorization).toBe('Bearer tok')
    await waitFor(() => expect(FakeStream.last).not.toBeNull())
    const stream = calls.find(c => c.url.endsWith('/v1/state/stream'))!
    expect(stream.url).toBe('http://aurora.test/v1/state/stream')
    expect((stream.init?.headers as Record<string, string>).Authorization).toBe('Bearer tok')
    expect((stream.init?.headers as Record<string, string>).Accept).toBe('text/event-stream')
    expect(screen.getByRole('button', { name: 'release t_blk' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'archive t_blk' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'unblock t_blk' })).toBeTruthy()

    act(() => FakeStream.last!.emit('delta', delta(4, { id: 't_b2', title: 'Second', status: 'blocked' }), 4))
    await screen.findByText('Second')
    expect(screen.getByRole('button', { name: 'release t_b2' })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'archive t_blk' }))
    await waitFor(() => expect(screen.queryByText('Blocked card')).toBeNull())
    const post = calls.find(c => c.url.endsWith('/v1/state/actions'))!
    expect(JSON.parse(String(post.init?.body))).toMatchObject({ action: 'archive', card_id: 't_blk', actor: 'desktop' })

    fireEvent.click(screen.getByRole('tab', { name: /Session/ }))
    expect(screen.getByRole('button', { name: 'release t_done' })).toBeTruthy()
  })

  it('surfaces Aurora errors instead of rendering a stale local board', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => json({ error: 'down' }, 503))
    )
    render(<AuroraDrawer client={{ baseUrl: 'http://aurora.test' }} />)
    expect((await screen.findByRole('alert')).textContent).toContain('503')
  })
})
