import { act, cleanup, render, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { receiveNoticeProjection, type SessionNotice, SessionNotices, SessionNoticeSurface } from './session-notices'

const scope = { sessionId: 'owner', profile: 'default', connectionId: 'notice-fixture' }

const notice = (event_id = 17, delivery_id = 3): SessionNotice => ({
  event_id,
  delivery_id,
  session_id: 'owner',
  event_kind: 'card.completed',
  payload: { title: 'Finished' }
})

const received = { session_id: 'owner', profile_name: 'default', materialized_count: 1, cursors: { owner: 17 } }

const page = (notices = [notice()], has_more = false) => ({
  session_id: 'owner',
  profile_name: 'default',
  notices,
  has_more,
  next_delivery_id: notices.at(-1)?.delivery_id ?? 0
})

beforeEach(() => {
  Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { api: vi.fn() } })
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

function wire() {
  return vi
    .spyOn(window.hermesDesktop, 'api')
    .mockImplementation(async request => (request.method === 'POST' ? received : page()))
}

describe('production ChatView SessionNotices', () => {
  it.each(['card.archived', 'card.superseded'] as const)('shows passive %s provenance without touching chat messages', async kind => {
    vi.spyOn(window.hermesDesktop, 'api').mockImplementation(async request => request.method === 'POST'
      ? received
      : page([{ ...notice(), event_kind: kind, payload: {
        title: 'Superseded slice', actor: 'other-profile', comment: 'Moved to replacement',
        linked_prs: ['https://github.com/example/replacement/pull/12']
      } }]))
    const mounted = render(<SessionNotices {...scope} />)
    await waitFor(() => expect(mounted.container.querySelectorAll('[data-event-id]')).toHaveLength(1))
    expect(mounted.container.textContent).toContain(kind)
    expect(mounted.container.textContent).toContain('other-profile')
    expect(mounted.container.textContent).toContain('Moved to replacement')
    expect(mounted.container.textContent).toContain('https://github.com/example/replacement/pull/12')
    expect(mounted.container.querySelector('[role="alert"]')).toBeNull()
  })

  it('gates the surface wrapper and forwards local and remote profile scope', async () => {
    const api = wire()
    const props = { gatewayOpen: true, selectedSessionId: 'owner', routeSessionMismatch: false, activeGatewayProfile: 'default' }
    const mounted = render(<SessionNoticeSurface {...props} gatewayOpen={false} />)

    expect(api).not.toHaveBeenCalled()
    mounted.rerender(<SessionNoticeSurface {...props} routeSessionMismatch />)
    expect(api).not.toHaveBeenCalled()
    mounted.rerender(<SessionNoticeSurface {...props} selectedSessionId={null} />)
    expect(api).not.toHaveBeenCalled()
    mounted.rerender(<SessionNoticeSurface {...props} />)
    await waitFor(() => expect(mounted.container.querySelectorAll('[data-event-id]')).toHaveLength(1))
    mounted.rerender(<SessionNoticeSurface {...props} modelOptionsOwnerConnectionId="remote" modelOptionsProfile="default" />)
    await waitFor(() => expect(api.mock.calls.some(([request]) => request.connectionId === 'remote')).toBe(true))
  })
  it('receives before GET through the real API client and renders source-keyed sideband, not alerts', async () => {
    const api = wire()
    const mounted = render(<SessionNotices {...scope} />)

    await waitFor(() => expect(mounted.container.querySelectorAll('[data-event-id]')).toHaveLength(1))
    expect(api.mock.calls.map(([request]) => [request.method ?? 'GET', request.path])).toEqual([
      ['POST', '/api/sessions/owner/notices/receive'],
      ['GET', '/api/sessions/owner/notices?include_lineage=true&limit=200&after_delivery_id=0']
    ])
    expect(api.mock.calls[0][0]).toMatchObject({
      connectionId: scope.connectionId,
      profile: scope.profile,
      body: { include_lineage: true, limit: 200 }
    })
    expect(mounted.container.querySelector('[role="alert"]')).toBeNull()
    expect(mounted.container.querySelector('[data-event-id="17"]')).not.toBeNull()
  })

  it('replays/upserts silently on polling and rehydrates newly authorized older IDs', async () => {
    const api = wire()
    vi.useFakeTimers()
    const mounted = render(<SessionNotices {...scope} includeLineage={false} />)

    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(mounted.container.querySelectorAll('[data-event-id]')).toHaveLength(1)
    const row = mounted.container.querySelector('[data-event-id="17"]')
    expect(api).toHaveBeenCalledTimes(2)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000)
    })
    expect(mounted.container.querySelectorAll('[data-event-id]')).toHaveLength(1)
    expect(mounted.container.querySelector('[data-event-id="17"]')).toBe(row)
    expect(api.mock.calls.map(([request]) => request.method ?? 'GET')).toEqual(['POST', 'GET', 'POST', 'GET'])
    api.mockImplementation(async request => (request.method === 'POST' ? received : page([notice(5, 1), notice()])))
    // Resolver membership can broaden without changing session or query scope.
    // A process-local narrow highwater would silently omit this older row.
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000) })
    expect(mounted.container.querySelectorAll('[data-event-id]')).toHaveLength(2)
    expect(mounted.container.querySelector('[data-event-id="17"]')).toBe(row)
    await act(async () => {
      mounted.rerender(<SessionNotices {...scope} includeLineage />)
    })
    expect(mounted.container.querySelectorAll('[data-event-id]')).toHaveLength(2)
    expect(
      api.mock.calls
        .filter(([request]) => request.method !== 'POST')
        .every(([request]) => request.path.endsWith('after_delivery_id=0'))
    ).toBe(true)
  })

  it('drains receive batches then GET pages with event identity independent of delivery order', async () => {
    const api = vi
      .spyOn(window.hermesDesktop, 'api')
      .mockResolvedValueOnce({ ...received, materialized_count: 200 })
      .mockResolvedValueOnce(received)
      .mockResolvedValueOnce(page([notice(90, 1)], true))
      .mockResolvedValueOnce(page([notice(5, 3), notice(90, 4)]))

    const result = await receiveNoticeProjection(scope)

    expect(result.map(row => row.event_id)).toEqual([5, 90])
    expect(api.mock.calls.map(([request]) => request.method ?? 'GET')).toEqual(['POST', 'POST', 'GET', 'GET'])
    expect(api.mock.calls[3][0].path).toContain('after_delivery_id=1')
  })

  it('never falls back to raw history or displays successful empty state on enrollment/CP failure', async () => {
    const api = vi.spyOn(window.hermesDesktop, 'api').mockRejectedValue(new Error('409 notice_receiver_not_enrolled'))
    const mounted = render(<SessionNotices {...scope} />)

    await waitFor(() =>
      expect(mounted.container.querySelector('[data-notice-error]')?.textContent).toContain(
        'notice_receiver_not_enrolled'
      )
    )
    expect(api).toHaveBeenCalledTimes(1)
    expect(mounted.container.querySelector('[data-session-notices]')).toBeNull()
  })

  it('stops 15s retry polling after 409 unenrolled refusal until scope changes', async () => {
    vi.useFakeTimers()
    const api = vi.spyOn(window.hermesDesktop, 'api').mockRejectedValue(new Error('409 notice_receiver_not_enrolled'))
    const mounted = render(<SessionNotices {...scope} />)

    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(api).toHaveBeenCalledTimes(1)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000)
    })
    expect(api).toHaveBeenCalledTimes(1)
    mounted.unmount()
  })

  it('discards in-flight foreign-scope results and fails closed on owner mismatch', async () => {
    const api = wire()
    let release!: (value: unknown) => void
    api.mockImplementationOnce(
      () =>
        new Promise(resolve => {
          release = resolve
        })
    )
    const mounted = render(<SessionNotices {...scope} />)

    mounted.rerender(<SessionNotices {...scope} profile="other" />)
    await waitFor(() =>
      expect(mounted.container.querySelector('[data-notice-error]')?.textContent).toContain('notice_owner_mismatch')
    )
    await act(async () => {
      release(received)
    })
    expect(mounted.container.querySelectorAll('[data-event-id]')).toHaveLength(0)
    expect(api.mock.calls.filter(([request]) => request.method !== 'POST')).toHaveLength(0)
  })

  it.skipIf(!process.env.HERMES_NOTICE_FIXTURE_ORIGIN)(
    'composed authenticated gateway through SessionNoticeSurface mount and fresh remount',
    async () => {
      const origin = process.env.HERMES_NOTICE_FIXTURE_ORIGIN!
      const sessionId = process.env.HERMES_NOTICE_FIXTURE_SESSION!
      const expected = process.env.HERMES_NOTICE_FIXTURE_EVENT!
      const profile = process.env.HERMES_NOTICE_FIXTURE_PROFILE ?? 'default'

      const api = vi.spyOn(window.hermesDesktop, 'api').mockImplementation(async request => {
        expect(request.profile).toBe(profile)

        const response = await fetch(`${origin}${request.path}`, {
          method: request.method ?? 'GET',
          headers: { Authorization: `Bearer ${process.env.HERMES_NOTICE_FIXTURE_TOKEN}`, 'Content-Type': 'application/json' },
          body: request.body === undefined ? undefined : JSON.stringify(request.body)
        })

        if (!response.ok) {
          throw new Error(`${response.status} ${await response.text()}`)
        }

        return response.json()
      })

      const surfaceProps = {
        gatewayOpen: true,
        selectedSessionId: sessionId,
        routeSessionMismatch: false,
        activeGatewayProfile: profile
      }

      const mounted = render(<SessionNoticeSurface {...surfaceProps} />)
      await waitFor(() => expect(mounted.container.querySelector(`[data-event-id="${expected}"]`)).not.toBeNull(), { timeout: 30_000 })
      expect(mounted.container.querySelectorAll('[data-event-id]')).toHaveLength(1)
      mounted.unmount()

      const replay = render(<SessionNoticeSurface {...surfaceProps} />)
      await waitFor(() => expect(replay.container.querySelector(`[data-event-id="${expected}"]`)).not.toBeNull(), { timeout: 30_000 })
      expect(replay.container.querySelectorAll('[data-event-id]')).toHaveLength(1)
      expect(api.mock.calls.map(([request]) => request.method ?? 'GET')).toEqual(['POST', 'GET', 'POST', 'GET'])
      expect(replay.container.querySelector('[role="alert"]')).toBeNull()
    }
  )
})
