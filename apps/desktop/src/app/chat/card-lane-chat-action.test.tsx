import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { HermesGateway } from '@/hermes'
import { I18nProvider } from '@/i18n'
import { $readOnlyStoredTranscripts, markStoredTranscriptReadOnly } from '@/store/read-only-transcript'
import { _resetSessionOwnerHintsForTests, setGatewayState, setSessionOwnerHint } from '@/store/session'
import { requestForSessionProfile } from '@/store/session-request-router'
import { knownOwnerForSession } from '@/store/session-states'

import { CardLaneChatAction } from './card-lane-chat-action'

vi.mock('@/store/session-request-router', async original => ({
  ...await original<Record<string, unknown>>(),
  requestForSessionProfile: vi.fn((_owner, request, method, params) => request(method, params))
}))

const request = vi.fn()
const gateway = { request } as unknown as HermesGateway

function Location() {
  return <output>{useLocation().pathname}</output>
}

function Harness({ id }: { id: string }) {
  return (
    <MemoryRouter>
      <I18nProvider configClient={null} initialLocale="en">
        <CardLaneChatAction gateway={gateway} storedSessionId={id} />
        <Location />
      </I18nProvider>
    </MemoryRouter>
  )
}

beforeEach(() => {
  $readOnlyStoredTranscripts.set(new Set())
  _resetSessionOwnerHintsForTests()
  for (const id of ['card_sess_t_123', 'card_sess_t_123__g2']) {
    setSessionOwnerHint(id, { connectionId: 'remote', profile: 'worker' })
  }
  vi.mocked(requestForSessionProfile).mockClear()
  setGatewayState('open')
  request.mockReset().mockResolvedValue({ connection: { base_url: 'https://cp.example.com', token: 'fixture-token' } })
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ card: { id: 't_123', owning_session_id: 'lane-chat' } }))))
})

afterEach(() => {
  cleanup()
  $readOnlyStoredTranscripts.set(new Set())
  _resetSessionOwnerHintsForTests()
  vi.unstubAllGlobals()
})

describe('card Lane Chat header action', () => {
  it.each([false, true])('preserves the destination owner without borrowing the worker route (known=%s)', async known => {
    const laneOwner = { connectionId: 'local', profile: 'default' }
    if (known) { setSessionOwnerHint('lane-chat', laneOwner) }
    markStoredTranscriptReadOnly('card_sess_t_123')
    render(<Harness id="card_sess_t_123" />)
    const button = await screen.findByRole('button', { name: 'Discuss in Lane Chat' })
    fireEvent.click(button)
    expect(knownOwnerForSession('lane-chat')).toEqual(known ? laneOwner : undefined)
    expect(screen.getByRole('status').textContent).toBe('/lane-chat')
  })

  it('resolves the exact card owner for a rotated transcript and navigates only on click', async () => {
    markStoredTranscriptReadOnly('card_sess_t_123__g2')
    render(<Harness id="card_sess_t_123__g2" />)
    const button = await screen.findByRole('button', { name: 'Discuss in Lane Chat' })
    expect(screen.getByRole('status').textContent).toBe('/')
    expect(fetch).toHaveBeenCalledWith('https://cp.example.com/v1/cards/t_123', expect.objectContaining({ headers: { Accept: 'application/json', Authorization: 'Bearer fixture-token' } }))
    fireEvent.click(button)
    expect(screen.getByRole('status').textContent).toBe('/lane-chat')
    expect(request.mock.calls.map(([method]) => method)).toEqual(['aurora.connection'])
    expect(requestForSessionProfile).toHaveBeenCalledWith({ connectionId: 'remote', profile: 'worker' }, expect.any(Function), 'aurora.connection', { profile: 'worker' })
  })

  it('does not resolve navigation through an unknown transcript owner', async () => {
    _resetSessionOwnerHintsForTests()
    markStoredTranscriptReadOnly('card_sess_t_123')
    render(<Harness id="card_sess_t_123" />)
    await act(async () => {})
    expect(request).not.toHaveBeenCalled()
    expect(fetch).not.toHaveBeenCalled()
    expect(screen.queryByRole('button')).toBeNull()
  })

  it.each([null, 'card_sess_t_other'])('offers no interactive destination for owner %s', async owner => {
    vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify({ card: { id: 't_123', owning_session_id: owner } })))
    markStoredTranscriptReadOnly('card_sess_t_123')
    render(<Harness id="card_sess_t_123" />)
    await waitFor(() => expect(fetch).toHaveBeenCalled())
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('does not show a late response for the transcript that was left', async () => {
    let resolve!: (response: Response) => void
    vi.mocked(fetch).mockReturnValue(new Promise(done => { resolve = done }))
    markStoredTranscriptReadOnly('card_sess_t_123')
    const view = render(<Harness id="card_sess_t_123" />)
    await waitFor(() => expect(fetch).toHaveBeenCalled())
    view.rerender(<Harness id="orphan" />)
    await act(async () => { resolve(new Response(JSON.stringify({ card: { id: 't_123', owning_session_id: 'lane-chat' } }))) })
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('does not look up non-card read-only transcripts', () => {
    markStoredTranscriptReadOnly('orphan')
    render(<Harness id="orphan" />)
    expect(request).not.toHaveBeenCalled()
    expect(fetch).not.toHaveBeenCalled()
  })
})
