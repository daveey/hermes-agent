import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
const { atom } = await vi.hoisted(() => import('nanostores'))
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const stores = vi.hoisted(() => ({ request: vi.fn() }))
vi.mock('@/store/gateway', () => ({ $gateway: atom<unknown>(null) }))
vi.mock('@/store/connections', () => ({ $activeConnectionId: atom('local') }))
vi.mock('@/store/profile', () => ({ $activeGatewayProfile: atom('default') }))
vi.mock('@/store/session', () => ({ $gatewayState: atom('open'), $selectedStoredSessionId: atom<string | null>('s1') }))

import { $gateway } from '@/store/gateway'
import { $activeGatewayProfile } from '@/store/profile'
import { $gatewayState, $selectedStoredSessionId } from '@/store/session'

import { AuroraWorkspace } from './aurora-workspace'

const card = {
  id: 't_one',
  title: 'Aurora card',
  status: 'blocked',
  owning_session_id: 's1',
  available_actions: ['unblock']
}

const snapshot = { cursor: 10, open_cards: [card] }
const json = (body: unknown) => new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } })
let stream: ReadableStreamDefaultController<Uint8Array>
const signals: AbortSignal[] = []
const fetchMock = vi.fn()

beforeEach(() => {
  stores.request.mockReset().mockResolvedValue({ connection: { base_url: 'https://aurora.test', token: 'private' } })
  $gateway.set({ request: stores.request } as never)
  $gatewayState.set('open')
  $activeGatewayProfile.set('default')
  $selectedStoredSessionId.set('s1')
  signals.length = 0
  fetchMock.mockReset().mockImplementation(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/stream')) {
      signals.push(init!.signal as AbortSignal)

      return new Response(
        new ReadableStream<Uint8Array>({
          start: controller => {
            stream = controller
          }
        })
      )
    }

    if (url.endsWith('/actions')) {
      return json({ state: { cursor: 12, open_cards: [] } })
    }

    return json(snapshot)
  })
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const mount = () =>
  render(
    <AuroraWorkspace>
      <span>Chat stays mounted</span>
    </AuroraWorkspace>
  )

describe('workspace Aurora mount', () => {
  it('resolves profile connection, renders SSE updates and sends every operator action directly', async () => {
    mount()
    await screen.findByRole('region', { name: 'Aurora board' })
    expect(stores.request).toHaveBeenCalledExactlyOnceWith('aurora.connection', { profile: 'default' })
    fireEvent.click(screen.getByRole('tab', { name: /Blocked/ }))
    await screen.findByText('Aurora card')

    for (const action of ['release', 'archive', 'unblock']) {
      act(() =>
        stream.enqueue(
          new TextEncoder().encode(`event: snapshot\ndata: ${JSON.stringify({ ...snapshot, cursor: 12 })}\n\n`)
        )
      )
      await screen.findByText('Aurora card')
      fireEvent.click(screen.getByRole('button', { name: `${action} t_one` }))
      await waitFor(() => expect(screen.queryByText('Aurora card')).toBeNull())
      expect(fetchMock).toHaveBeenCalledWith(
        'https://aurora.test/v1/state/actions',
        expect.objectContaining({
          method: 'POST',
          headers: expect.objectContaining({ Authorization: 'Bearer private' }),
          body: JSON.stringify({ action, card_id: 't_one', actor: 'desktop', note: null })
        })
      )
    }

    expect(screen.getByText('Chat stays mounted')).toBeTruthy()
    expect(stores.request).toHaveBeenCalledTimes(1)
    expect(fetchMock.mock.calls.every(([url]) => String(url).startsWith('https://aurora.test/v1/state'))).toBe(true)
  })

  it('does not mount a board or fetch when Aurora is unconfigured or an old runtime lacks the method', async () => {
    stores.request.mockResolvedValue({ connection: null })
    const view = mount()
    await waitFor(() => expect(stores.request).toHaveBeenCalledTimes(1))
    expect(screen.queryByLabelText('Aurora')).toBeNull()
    expect(fetchMock).not.toHaveBeenCalled()
    stores.request.mockRejectedValue({ code: -32601, message: 'Method not found' })
    act(() => $activeGatewayProfile.set('old'))
    await waitFor(() => expect(stores.request).toHaveBeenCalledTimes(2))
    expect(screen.queryByLabelText('Aurora')).toBeNull()
    view.unmount()
  })

  it('aborts the old stream and ignores late configuration when the profile changes', async () => {
    mount()
    await screen.findByRole('region', { name: 'Aurora board' })
    let resolveOld!: (value: unknown) => void
    stores.request.mockImplementationOnce(
      () =>
        new Promise(resolve => {
          resolveOld = resolve
        })
    )
    act(() => $activeGatewayProfile.set('slow'))
    await waitFor(() => expect(stores.request).toHaveBeenCalledTimes(2))
    expect(signals[0].aborted).toBe(true)
    expect(screen.queryByLabelText('Aurora')).toBeNull()
    stores.request.mockResolvedValue({ connection: null })
    act(() => $activeGatewayProfile.set('clean'))
    await waitFor(() => expect(stores.request).toHaveBeenCalledTimes(3))
    await act(async () => resolveOld({ connection: { base_url: 'https://wrong.test', token: 'wrong' } }))
    expect(screen.queryByLabelText('Aurora')).toBeNull()
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('wrong.test'))).toBe(false)
  })

  it('retires credentials and actions across a reconnect of the same gateway object', async () => {
    mount()
    await screen.findByRole('region', { name: 'Aurora board' })
    const oldGateway = $gateway.get()
    act(() => $gatewayState.set('closed'))
    expect(signals[0].aborted).toBe(true)
    expect(screen.queryByLabelText('Aurora')).toBeNull()
    let reject!: (reason: unknown) => void
    stores.request.mockImplementationOnce(
      () =>
        new Promise((_resolve, fail) => {
          reject = fail
        })
    )
    act(() => $gatewayState.set('open'))
    await waitFor(() => expect(stores.request).toHaveBeenCalledTimes(2))
    expect($gateway.get()).toBe(oldGateway)
    expect(screen.queryByLabelText('Aurora')).toBeNull()
    await act(async () => reject({ code: -32601, message: 'Method not found' }))
    expect(screen.queryByRole('button', { name: /t_one/ })).toBeNull()
    expect(screen.queryByLabelText('Aurora')).toBeNull()
  })

  it('rehomes session filtering without retaining the previous session snapshot or cursor', async () => {
    mount()
    await screen.findByRole('region', { name: 'Aurora board' })
    fireEvent.click(screen.getByRole('tab', { name: /Session/ }))
    await screen.findByText('Aurora card')
    fetchMock.mockImplementation(async (url: string) =>
      url.endsWith('/stream')
        ? new Response(new ReadableStream())
        : json({ cursor: 1, open_cards: [{ ...card, title: 'Other session', owning_session_id: 's2' }] })
    )
    act(() => $selectedStoredSessionId.set('s2'))
    fireEvent.click(screen.getByRole('tab', { name: /Session/ }))
    await screen.findByText('Other session')
    expect(screen.queryByText('Aurora card')).toBeNull()
    expect(signals[0].aborted).toBe(true)
    expect(fetchMock).toHaveBeenCalledWith('https://aurora.test/v1/state?session=s2', expect.anything())
  })
})
